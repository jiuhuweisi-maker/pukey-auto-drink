import time, cv2, numpy as np
import win32gui, win32api
import auto_drink as a

r = a.find_game_window()
a.focus_game_window(r)
time.sleep(0.5)

# 试几个候选位置（参考坐标）
candidates = [
    (950, 1010, '选吧按钮中心'),
    (950, 960, '选吧按钮偏上'),
    (475, 505, '桌面缩放图对应位置换算一半'),  # 检验缩放假设
    (950, 700, '中间卡牌'),
]
for rx, ry, label in candidates:
    sx, sy = a.ref_to_screen(r, rx, ry)
    print('TRY', label, 'ref', (rx, ry), 'screen', (sx, sy))
    win32api.SetCursorPos((sx, sy))
    time.sleep(0.2)
    win32api.mouse_event(0x0002, 0, 0)  # LEFTDOWN
    time.sleep(0.1)
    win32api.mouse_event(0x0004, 0, 0)  # LEFTUP
    time.sleep(1.2)
    img = a.to_ref(a.grab(r))
    conf = a.find_template(img, 'confirm_button.png', 0.72)
    choose = a.find_template(img, 'choose_button.png', 0.7)
    print('  -> confirm', bool(conf), 'choose', bool(choose))
    cv2.imencode('.png', img)[1].tofile(r'D:\游戏测试\click_' + label[:4] + '.png')
    if conf:
        print('  SUCCESS! now in drink phase')
        break
