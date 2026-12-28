import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
import yfinance as yf
from lightgbm import LGBMClassifier
from sklearn.metrics import classification_report, accuracy_score, precision_score

import sys
from pathlib import Path

# Allow `python research/<script>.py` from the project root
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from research.features import fair_value_gaps, market_structure, purged_split

def train_mtf_smc_lightgbm():
    print("กำลังดึงข้อมูล Bitcoin 1H ย้อนหลัง 720 วัน...")
    df = yf.download("BTC-USD", period="720d", interval="1h")
    
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.apply(pd.to_numeric, errors='coerce').dropna()

    print("กำลังสกัดโครงสร้าง SMC และ Multi-Timeframe Context...")
    
    # 1. Higher Timeframe Context (จำลองภาพใหญ่บนกราฟ 1H)
    # EMA 200 ชั่วโมง (เทียบเท่าประมาณ 8 วัน) เพื่อดูว่าเทรนด์หลักอยู่ฝั่งไหน
    df['EMA_200'] = df['Close'].ewm(span=200, adjust=False).mean()
    df['Macro_Trend'] = np.where(df['Close'] > df['EMA_200'], 1, -1)
    
    # 2. SMC Features (โครงสร้างระดับ 1H) จาก swing ที่ยืนยันแล้วเท่านั้น
    # เดิมใช้ rolling(11, center=True) ซึ่งแอบดูอนาคต 5 ชั่วโมง ทำให้ precision สูงเกินจริง
    gaps = fair_value_gaps(df['High'], df['Low'])
    df['FVG_Bullish'] = gaps['fvg_bullish'].astype(int)
    df['FVG_Bearish'] = gaps['fvg_bearish'].astype(int)

    structure = market_structure(df['High'], df['Low'], df['Close'], window=5)
    df['Last_Resistance'] = structure['last_resistance']
    df['Last_Support'] = structure['last_support']

    # 3. Confluence Indicator (การผสานพลัง)
    # บอก AI ว่าตอนนี้เกิด BOS ຂาขึ้น "ในขณะที่" เทรนด์หลักก็เป็นขาขึ้นด้วยหรือไม่
    df['BOS_Up'] = structure['bos_up'].astype(int)
    df['BOS_Down'] = structure['bos_down'].astype(int)
    
    df['Strong_Buy_Signal'] = np.where((df['BOS_Up'] == 1) & (df['Macro_Trend'] == 1), 1, 0)
    df['Trap_Buy_Signal'] = np.where((df['BOS_Up'] == 1) & (df['Macro_Trend'] == -1), 1, 0)

    # 4. Target (คงเป้าหมายเดิม 0.3% ใน 3 ชั่วโมง)
    horizon = 3
    df['Forward_3H_Return'] = df['Close'].shift(-horizon) / df['Close'] - 1
    df['Target'] = np.where(df['Forward_3H_Return'] > 0.003, 1, 0)

    # แถวที่ยังไม่มีแนวรับ/ต้าน หรือยังไม่รู้ผลอีก 3 ชั่วโมงข้างหน้า ใช้เทรนไม่ได้
    df = df.dropna(subset=['Last_Resistance', 'Last_Support', 'Forward_3H_Return'])

    # 5. Time-Series Split 80/20 เว้นช่องว่าง 3 แท่ง
    # label ของ 3 แถวสุดท้ายของชุด train ใช้ราคาในช่วง test จึงตัดทิ้ง
    features = ['Macro_Trend', 'FVG_Bullish', 'FVG_Bearish', 'BOS_Up', 'BOS_Down', 'Strong_Buy_Signal', 'Trap_Buy_Signal']
    train_rows, test_rows = purged_split(len(df), train_frac=0.8, horizon=horizon)

    X_train, y_train = df[features].iloc[train_rows], df['Target'].iloc[train_rows]
    X_test, y_test = df[features].iloc[test_rows], df['Target'].iloc[test_rows]

    print("กำลังเทรนโมเดล LightGBM (MTF SMC Mode)...")
    model = LGBMClassifier(
        n_estimators=100,
        max_depth=4,
        learning_rate=0.03,
        class_weight='balanced',
        random_state=42,
        verbose=-1
    )
    model.fit(X_train, y_train)

    # 6. คัดกรองสัญญาณ
    y_pred_proba = model.predict_proba(X_test)[:, 1]
    threshold = 0.60
    y_pred = np.where(y_pred_proba >= threshold, 1, 0)

    total_days = len(y_test) / 24
    total_trades = sum(y_pred)

    acc = accuracy_score(y_test, y_pred)
    prec = precision_score(y_test, y_pred, zero_division=0)

    print("\n" + "="*50)
    print(" 🦅 ผลการทดสอบโมเดล SMC + ภาพใหญ่ (Macro Trend)")
    print("="*50)
    print(f"ระยะเวลา Test: {total_days:.1f} วัน")
    print(f"จำนวนครั้งที่ AI สั่งเทรด: {total_trades} ครั้ง (เฉลี่ย {total_trades/total_days:.1f} ครั้ง/วัน)")
    print(f"Precision (ทายขึ้นแล้วพุ่งจริง): {prec * 100:.2f}%")
    print("\nรายงานเชิงลึก:")
    print(classification_report(y_test, y_pred, target_names=['Sideway/Down (0)', 'Strong Up (1)'], zero_division=0))

if __name__ == "__main__":
    train_mtf_smc_lightgbm()