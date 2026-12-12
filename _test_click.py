import time, cv2, numpy as np
import win32gui
import auto_drink as a

r = a.find_game_window()
print('focus:', a.focus_game_window(r))
print('foreground:', win32gui.GetForegroundWindow(), 'want:', r['hwnd'])
time.sleep(0.5)

# 参考坐标 -> 屏幕坐标
sx, sy = a.ref_to_screen(r, 950, 1010)
print('click screen:', sx, sy)

# 屏幕抓图（看真实前台）
import mss
with mss.mss() as sct:
    mon = {'left': 0, 'top': 0, 'width': 2560, 'height': 1600}
    scr = np.array(sct.grab(mon))[:, :, :3]
cv2.imencode('.png', cv2.resize(scr, (960, 600)))[1].tofile(r'D:\游戏测试\screen_before.png')

a.pyautogui.click(sx, sy)
time.sleep(1.5)
print('foreground after:', win32gui.GetForegroundWindow())

img = a.to_ref(a.grab(r))
cv2.imencode('.png', img)[1].tofile(r'D:\游戏测试\after_click2.png')
print('confirm', a.find_template(img, 'confirm_button.png', 0.72))
print('choose', a.find_template(img, 'choose_button.png', 0.7))
print('state', a.read_state(img))
