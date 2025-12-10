import machine
import time
import network
import socket
import json
import gc
from micropython import const

# === Конфигурация ===
R_SERIES = const(3320.0)
V_EXC = const(3.3)
CAL_FILE = "calibration.json"

# I2C
i2c = machine.I2C(0, scl=machine.Pin(22), sda=machine.Pin(21), freq=400_000)

# === ADS1115 ===
class ADS1115:
    def __init__(self, i2c, addr=0x48):
        self.i2c = i2c
        self.addr = addr

    def read_voltage(self, ch):
        if not 0 <= ch <= 3:
            raise ValueError("Channel 0-3")
        mux = (4 + ch) << 12
        config = 0x8000 | mux | 0x0200 | 0x0100 | 0x0080 | 0x0003
        buf = bytearray([1, (config >> 8) & 0xFF, config & 0xFF])
        self.i2c.writeto(self.addr, buf)
        time.sleep_ms(10)
        self.i2c.writeto(self.addr, b'\x00')
        data = self.i2c.readfrom(self.addr, 2)
        raw = (data[0] << 8) | data[1]
        if raw & 0x8000:
            raw -= 65536
        return raw * 0.000125

# === Cu100 → температура ===
def cu100_to_temp(R):
    if R <= 0:
        return float('nan')
    R0 = 100.0
    if R >= R0:
        t = (R / R0 - 1.0) / 0.00428
    else:
        t = (R / R0 - 1.0) / (0.00428 + 1.5e-6 * (R / R0 - 1.0))
    return max(-200.0, min(200.0, t))

# === Расчёт R по напряжению на ТСМ ===
def calc_tcm_resistance(v_tcm, R_series=R_SERIES, V_exc=V_EXC):
    if v_tcm <= 0 or v_tcm >= V_exc:
        return 0.0
    return v_tcm * R_series / (V_exc - v_tcm)

# === Загрузка калибровки ===
def load_calibration():
    try:
        with open(CAL_FILE, "r") as f:
            data = json.load(f)
            cal = {}
            for i in range(4):
                key = f"ch{i}"
                if key in data:
                    r0 = data[key].get("r0", 100.0)
                    r1 = data[key].get("r1", 200.0)
                    cal[i] = (r0, r1)
                else:
                    cal[i] = (100.0, 200.0)
            return cal
    except:
        return {i: (100.0, 200.0) for i in range(4)}

# === Сохранение калибровки ===
def save_calibration(cal_dict):
    data = {}
    for i in range(4):
        r0, r1 = cal_dict[i]
        data[f"ch{i}"] = {"r0": r0, "r1": r1}
    with open(CAL_FILE, "w") as f:
        json.dump(data, f)

# === Применение калибровки ===
def apply_calibration(r_raw, r0_meas, r1_meas):
    # Идеальные точки
    R0_IDEAL = 100.0
    R1_IDEAL = 200.0

    # Если точки совпадают — невозможно
    if abs(r1_meas - r0_meas) < 0.01:
        # Используем одноточечную калибровку
        return r_raw * (R0_IDEAL / r0_meas) if r0_meas != 0 else r_raw

    # Линейная коррекция: R_true = a * R_raw + b
    a = (R1_IDEAL - R0_IDEAL) / (r1_meas - r0_meas)
    b = R0_IDEAL - a * r0_meas
    return a * r_raw + b

# === Веб-интерфейс ===
def web_page(temps, resistances, cal_data, message=""):
    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>TCM-100M: 2-точечная калибровка</title>
        <style>
            body { font-family: Arial, sans-serif; margin: 20px; background: #f9f9f9; }
            h1 { color: #2c3e50; }
            .channel { background: white; padding: 15px; margin: 12px 0; border-radius: 6px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
            .temp { font-size: 1.3em; color: #e74c3c; font-weight: bold; }
            .cal { color: #27ae60; font-weight: bold; }
            button { padding: 8px 12px; margin: 4px; border: none; border-radius: 4px; cursor: pointer; }
            .btn-refresh { background: #3498db; color: white; }
            .btn-cal100 { background: #2ecc71; color: white; }
            .btn-cal200 { background: #f39c12; color: white; }
            .message { padding: 10px; background: #d4edda; border: 1px solid #c3e6cb; border-radius: 4px; margin: 10px 0; color: #155724; }
            .warn { background: #fff3cd; border: 1px solid #ffeaa7; color: #856404; }
        </style>
    </head>
    <body>
        <h1>🌡️ TCM-100M: Калибровка по 2 точкам</h1>
    """
    if message:
        cls = "warn" if "незавершена" in message else ""
        html += f'<div class="message {cls}">{message}</div>'

    html += '''
        <form method="GET" style="margin: 15px 0;">
            <button type="submit" class="btn-refresh">🔄 Обновить показания</button>
        </form>
    '''

    for i in range(4):
        t = temps[i]
        r_raw = resistances[i]
        r0_meas, r1_meas = cal_data[i]
        t_str = f"{t:.2f}°C" if not (t != t) else "Ошибка"

        html += f"""
        <div class="channel">
            <h3>Канал {i}</h3>
            <p>Измерено: <strong>{r_raw:.3f} Ω</strong></p>
            <p>Температура: <span class="temp">{t_str}</span></p>
            <p>Калибровка:
                <span class="cal">100 Ом → {r0_meas:.3f} Ω</span> |
                <span class="cal">200 Ом → {r1_meas:.3f} Ω</span>
            </p>
            <form method="GET" style="display:inline;">
                <input type="hidden" name="cal100" value="{i}">
                <button type="submit" class="btn-cal100">✅ Калибровка: 100 Ом</button>
            </form>
            <form method="GET" style="display:inline;">
                <input type="hidden" name="cal200" value="{i}">
                <button type="submit" class="btn-cal200">🔥 Калибровка: 200 Ом</button>
            </form>
        </div>
        """
    html += """
    </body>
    </html>
    """
    return html

# === Основной цикл ===
def main():
    print("Запуск Wi-Fi AP...")
    ap = network.WLAN(network.AP_IF)
    ap.config(essid='TCM-Monitor', password='12345678')
    ap.active(True)
    while not ap.active():
        time.sleep(0.1)
    ip = ap.ifconfig()[0]
    print(f"Доступ: http://{ip}")

    try:
        ads = ADS1115(i2c, 0x48)
        print("ADS1115: OK")
    except Exception as e:
        print("ADS1115 ошибка:", e)
        return

    cal_data = load_calibration()  # dict: {0: (r0, r1), ...}
    print("Калибровка загружена")

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('', 80))
    s.listen(5)

    while True:
        try:
            # Считываем текущие значения
            temps = [0.0] * 4
            resistances = [0.0] * 4
            for ch in range(4):
                v = ads.read_voltage(ch)
                r_raw = calc_tcm_resistance(v)
                resistances[ch] = r_raw
                r0_meas, r1_meas = cal_data[ch]
                r_corr = apply_calibration(r_raw, r0_meas, r1_meas)
                t = cu100_to_temp(r_corr)
                temps[ch] = t

            conn, addr = s.accept()
            request = conn.recv(1024).decode()
            conn.settimeout(3.0)

            message = ""
            updated = False

            # === Калибровка 100 Ом ===
            if "cal100=" in request:
                try:
                    ch = int(request.split("cal100=")[1].split()[0].split('&')[0])
                    if 0 <= ch <= 3:
                        cal_data[ch] = (resistances[ch], cal_data[ch][1])
                        save_calibration(cal_data)
                        updated = True
                        message = f"✅ Калибровка канала {ch}: точка 100 Ом установлена = {resistances[ch]:.3f} Ом"
                except Exception as e:
                    message = f"❌ Ошибка калибровки 100 Ом: {e}"

            # === Калибровка 200 Ом ===
            elif "cal200=" in request:
                try:
                    ch = int(request.split("cal200=")[1].split()[0].split('&')[0])
                    if 0 <= ch <= 3:
                        cal_data[ch] = (cal_data[ch][0], resistances[ch])
                        save_calibration(cal_data)
                        updated = True
                        message = f"🔥 Калибровка канала {ch}: точка 200 Ом установлена = {resistances[ch]:.3f} Ом"
                except Exception as e:
                    message = f"❌ Ошибка калибровки 200 Ом: {e}"

            if not message:
                # Проверим, есть ли каналы с незавершённой калибровкой
                incomplete = [i for i in range(4) if cal_data[i][0] == 100.0 and cal_data[i][1] == 200.0]
                if incomplete:
                    message = "⚠️ Калибровка не завершена. Подключите эталоны и нажмите кнопки."

            response = web_page(temps, resistances, cal_data, message)
            conn.send('HTTP/1.1 200 OK\n')
            conn.send('Content-Type: text/html\n')
            conn.send('Connection: close\n\n')
            conn.sendall(response)
            conn.close()
            gc.collect()

        except Exception as e:
            print("Ошибка:", e)
            time.sleep(1)

if __name__ == "__main__":
    main()
