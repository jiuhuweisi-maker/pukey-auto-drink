import cv2, numpy as np, os
import auto_drink as a

# 对决按钮来自有卡牌那张画面，右下粉色按钮
img = cv2.imdecode(np.fromfile(r'D:\游戏测试\after_click_small.png', dtype='uint8'), 1)
x1, y1, x2, y2 = (1560, 830, 1850, 930)
cv2.imencode('.png', img[y1:y2, x1:x2])[1].tofile(
    os.path.join(a.TPL_DIR, 'duel_button.png'))
print('duel crop', img[y1:y2, x1:x2].shape)

for src in [r'D:\游戏测试\after_click_small.png', r'D:\游戏测试\cur.png']:
    im = cv2.imdecode(np.fromfile(src, dtype='uint8'), 1)
    scores = {}
    for n in ['duel_button.png', 'choose_button.png', 'view_state.png', 'confirm_button.png']:
        hit = a.find_template(im, n, 0.5)
        scores[n] = round(hit[2], 2) if hit else None
    print(os.path.basename(src), scores)
