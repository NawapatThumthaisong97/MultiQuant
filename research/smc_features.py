import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
import os
import sys
from pathlib import Path

# Allow `python research/<script>.py` from the project root
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from research.features import (
    confirmed_swing_highs,
    confirmed_swing_lows,
    fair_value_gaps,
    market_structure,
)

def calculate_fvg(df):
    """ตรวจหา Fair Value Gap (FVG) / ช่องว่างราคารายใหญ่ (ใช้แท่ง t-2 ถึง t เท่านั้น)"""
    gaps = fair_value_gaps(df['High'], df['Low'])
    df['FVG_Bullish'] = gaps['fvg_bullish'].astype(int)
    df['FVG_Bearish'] = gaps['fvg_bearish'].astype(int)
    return df

def calculate_swing_fractals(df, window=5):
    """หาแนวรับ-แนวต้านจาก Swing High / Low ที่ยืนยันแล้ว

    Swing ที่แท่ง t-window จะรู้ได้ก็ต่อเมื่อแท่ง t ปิดแล้ว
    (เดิมใช้ rolling(center=True) ซึ่งแอบดูแท่งอนาคต window แท่ง)
    """
    df['Swing_High'] = confirmed_swing_highs(df['High'], window).astype(int)
    df['Swing_Low'] = confirmed_swing_lows(df['Low'], window).astype(int)
    structure = market_structure(df['High'], df['Low'], df['Close'], window)
    df['Last_Resistance'] = structure['last_resistance']
    df['Last_Support'] = structure['last_support']
    df['Break_Resistance'] = structure['bos_up'].astype(int)
    df['Break_Support'] = structure['bos_down'].astype(int)
    return df

def calculate_volume_profile_poc(df, bins=50):
    """หา Point of Control (POC) โซนราคาที่มีการซื้อขายมากที่สุด"""
    price_bins = np.linspace(df['Low'].min(), df['High'].max(), bins)
    volume_by_price = np.zeros(bins - 1)
    
    for i in range(len(df)):
        low, high, vol = df['Low'].iloc[i], df['High'].iloc[i], df['Volume'].iloc[i]
        for j in range(len(price_bins) - 1):
            if low <= price_bins[j+1] and high >= price_bins[j]:
                volume_by_price[j] += vol
                
    poc_index = np.argmax(volume_by_price)
    poc_price = (price_bins[poc_index] + price_bins[poc_index + 1]) / 2
    return poc_price

def extract_and_report_smc():
    file_path = "data/processed/btc_2y_cleaned.csv"
    
    # 1. โหลดข้อมูล
    try:
        df = pd.read_csv(file_path, index_col=0, parse_dates=True)
    except FileNotFoundError:
        print("ไม่พบไฟล์ข้อมูล กรุณารัน data_analysis.py เพื่อสร้างข้อมูลก่อนครับ")
        return

    if 'High' not in df.columns or 'Low' not in df.columns:
        print("ข้อมูลไม่มี High/Low ไม่สามารถคำนวณ SMC ได้ครับ")
        return

    # 2. คำนวณฟีเจอร์ SMC
    df = calculate_fvg(df)
    df = calculate_swing_fractals(df, window=5)
    # ไม่สุ่ม Volume แทนข้อมูลจริงอีกต่อไป: ถ้าไม่มี Volume ก็ไม่คำนวณ POC
    poc_price = calculate_volume_profile_poc(df) if 'Volume' in df.columns else None

    # 3. สรุปผลลัพธ์ (พ่นข้อมูลออกมาตามรีเควสต์)
    bullish_fvg_count = df['FVG_Bullish'].sum()
    bearish_fvg_count = df['FVG_Bearish'].sum()
    bos_up_count = df['Break_Resistance'].sum()
    bos_down_count = df['Break_Support'].sum()
    current_resistance = df['Last_Resistance'].iloc[-1]
    current_support = df['Last_Support'].iloc[-1]

    print("\n" + "="*55)
    print(" 📊 สรุปข้อมูล Smart Money Concepts (SMC) ที่ตรวจพบ ")
    print("="*55)
    
    print(f"🔹 1. Fair Value Gap (ช่องว่างราคารายใหญ่):")
    print(f"   - พบ Bullish FVG (แรงซื้อกระชากทิ้งช่องว่าง): {bullish_fvg_count} จุด")
    print(f"   - พบ Bearish FVG (แรงขายกระชากทิ้งช่องว่าง): {bearish_fvg_count} จุด")
    
    print(f"\n🔹 2. Volume Profile (พฤติกรรมสะสมวอลุ่ม):")
    if poc_price is None:
        print("   - ไม่มีคอลัมน์ Volume จึงไม่คำนวณ POC")
    else:
        print(f"   - Point of Control (POC): ราคาประมาณ ${poc_price:,.2f}")
    print(f"     (นี่คือโซนราคาที่มีคนติดดอย หรือรอซื้อมากที่สุด ถือเป็นแม่เหล็กดึงดูดราคา)")

    print(f"\n🔹 3. Market Structure (โครงสร้างตลาด):")
    print(f"   - แนวต้านล่าสุด (Last Resistance): ${current_resistance:,.2f}")
    print(f"   - แนวรับล่าสุด (Last Support): ${current_support:,.2f}")
    print(f"   - จำนวนครั้งที่ราคาทะลุแนวต้าน (BOS ขาขึ้น): {bos_up_count} ครั้ง")
    print(f"   - จำนวนครั้งที่ราคาทะลุแนวรับ (BOS ขาลง): {bos_down_count} ครั้ง")
    print("="*55 + "\n")

    # 4. พล็อตกราฟซูมดู 100 วันล่าสุด
    recent_df = df.iloc[-100:]
    fig, ax = plt.subplots(figsize=(12, 6))
    ax.plot(recent_df.index, recent_df['Close'], color='black', alpha=0.5, label='BTC Price')
    
    ax.step(recent_df.index, recent_df['Last_Resistance'], color='red', alpha=0.3, label='Resistance', where='post')
    ax.step(recent_df.index, recent_df['Last_Support'], color='green', alpha=0.3, label='Support', where='post')
    
    fvg_b = recent_df[recent_df['FVG_Bullish'] == 1]
    ax.scatter(fvg_b.index, fvg_b['Low'], marker='^', color='green', s=100, label='Bullish FVG')
    
    if poc_price is not None:
        ax.axhline(y=poc_price, color='purple', linestyle='--', linewidth=2, label=f'POC ({poc_price:,.0f})')
    
    ax.set_title('SMC & Market Structure (Last 100 Days)')
    ax.legend()
    plt.grid(alpha=0.2)
    plt.show()

if __name__ == "__main__":
    extract_and_report_smc()