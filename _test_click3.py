import time, cv2
import auto_drink as a

r = a.find_game_window()
a.focus_game_window(r)
time.sleep(0.5)

# 问号界面三杯位置（参考坐标 1920x1199），从截图看三杯约在 y=580, x=340/480/620
cups = [(340, 580), (480, 580), (620, 580)]
for rx, ry in cups:
    sx, sy = a.ref_to_screen(r, rx, ry)
    print('TRY cup ref', (rx, ry), 'screen', (sx, sy))
    a.pyautogui.click(sx, sy)
    time.sleep(1.0)
    img = a.to_ref(a.grab(r))
    cv2.imencode('.png', img)[1].tofile(r'D:\游戏测试\cup_click.png')
    print('  confirm', a.find_template(img, 'confirm_button.png', 0.72))
    print('  choose', a.find_template(img, 'choose_button.png', 0.7))
    print('  state', a.read_state(img))
    if a.find_template(img, 'confirm_button.png', 0.72):
        print('  SUCCESS - 进入喝酒选杯阶段')
        break
