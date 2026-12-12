"""只读观察：抓游戏画面变化并存图，不点击、不按键，绝不干扰玩家。"""
import os
import time
import cv2
import numpy as np
import auto_drink as a

OUT = r'D:\游戏测试\observe'
os.makedirs(OUT, exist_ok=True)
DURATION = 300  # 观察 5 分钟

r = a.find_game_window()
if not r:
    print('NO GAME WINDOW')
    raise SystemExit(1)

prev = None
count = 0
start = time.time()
log_path = os.path.join(OUT, 'log.txt')
with open(log_path, 'w', encoding='utf-8') as logf:
    logf.write('observe start\n')
    while time.time() - start < DURATION:
        img = a.to_ref(a.grab(r))
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        small = cv2.resize(gray, (240, 150))
        diff = 0 if prev is None else float(np.abs(small.astype(np.int16) - prev.astype(np.int16)).mean())
        if prev is None or diff > 2.5:
            count += 1
            name = 'f%03d' % count
            cv2.imencode('.png', img)[1].tofile(os.path.join(OUT, name + '.png'))
            # 右下角区域（跳过按钮常见位置）单独裁一份
            cv2.imencode('.png', img[820:1000, 1400:1920])[1].tofile(
                os.path.join(OUT, name + '_br.png'))
            line = '%s t=%.1f diff=%.1f' % (name, time.time() - start, diff)
            print(line, flush=True)
            logf.write(line + '\n')
            logf.flush()
            prev = small
        time.sleep(0.25)
print('OBSERVE DONE, frames=', count)
