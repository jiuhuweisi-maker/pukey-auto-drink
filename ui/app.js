(() => {
  "use strict";

  const stateCache = {
    initialized: false,
    endings: [],
    progress: {},
    current_ending: "00_free_mode",
    lastAction: "",
    lastLogCount: 0,
    lastLogVersion: -1,
    logPaused: false,
    logFollow: true,
    lastVersion: -1,
    app: null,
    appSig: "",
  };

  function callApi(method, ...args) {
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api[method] === "function") {
      return window.pywebview.api[method](...args);
    }
    return Promise.resolve(null);
  }

  // ---------------- 左侧导航滑动指示条与切页 ----------------
  const navItems = Array.from(document.querySelectorAll(".nav-item"));
  const navIndicator = document.getElementById("navIndicator");
  const pages = Array.from(document.querySelectorAll(".page"));

  function switchPage(idx) {
    const item = navItems[idx];
    if (!item) return;

    navItems.forEach((el, i) => el.classList.toggle("active", i === idx));
    const offsetY = item.offsetTop;
    if (navIndicator) {
      navIndicator.style.transform = `translateY(${offsetY}px)`;
    }

    const targetId = item.getAttribute("data-page");
    pages.forEach((p) => {
      p.classList.toggle("active", p.id === targetId);
    });
  }

  navItems.forEach((btn, idx) => {
    btn.addEventListener("click", () => switchPage(idx));
  });

  // ---------------- 外链统一出口 ----------------
  // 所有 http(s) 链接一律交给 Python 后端 open_external_url -> 系统默认浏览器，
  // 绝不让 WebView2 在控制中心内部导航（否则整个界面会被网页顶掉）。
  function openExternal(url) {
    if (!url) return;
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.open_external_url === "function") {
      callApi("open_external_url", url).catch(() => {});
      return;
    }
    // 仅浏览器预览（无 pywebview 桥）退化为新标签页
    window.open(url, "_blank", "noopener");
  }

  // 兜底：任何 <a href="http..."> 都被拦截改写，防止误加锚点后界面丢失
  document.addEventListener(
    "click",
    (ev) => {
      const anchor = ev.target && ev.target.closest ? ev.target.closest("a[href]") : null;
      if (!anchor) return;
      const href = anchor.getAttribute("href") || "";
      if (!/^https?:\/\//i.test(href)) return;
      ev.preventDefault();
      openExternal(href);
    },
    true
  );

  // ---------------- 「关于」页面：版本与作者链接 ----------------
  const LINK_ICONS = {
    site: '<circle cx="12" cy="12" r="9" /><path d="M3 12h18" /><path d="M12 3a15 15 0 0 1 0 18a15 15 0 0 1 0-18" />',
    x: '<path d="M5 4l14 16" /><path d="M19 4L5 20" />',
    bilibili: '<rect x="3" y="7.5" width="18" height="12.5" rx="3" /><path d="m8.5 3 2.5 2.5L13.5 3" /><path d="M9.5 12v3.5" /><path d="M14.5 12v3.5" />',
  };

  function makeLinkRow(item) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "about-link-row";
    row.setAttribute("data-url", item.url || "");
    row.title = item.url || "";

    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("class", "about-link-icon");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("fill", "none");
    icon.setAttribute("stroke", "currentColor");
    icon.setAttribute("stroke-width", "1.5");
    icon.setAttribute("stroke-linecap", "round");
    icon.setAttribute("stroke-linejoin", "round");
    icon.innerHTML = LINK_ICONS[item.id] || LINK_ICONS.site;

    const label = document.createElement("span");
    label.className = "about-link-label";
    label.textContent = item.label || "";

    const value = document.createElement("span");
    value.className = "about-link-value tabular";
    value.textContent = item.display || "";

    const arrow = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    arrow.setAttribute("class", "about-link-arrow");
    arrow.setAttribute("viewBox", "0 0 24 24");
    arrow.setAttribute("fill", "none");
    arrow.setAttribute("stroke", "currentColor");
    arrow.setAttribute("stroke-width", "1.5");
    arrow.setAttribute("stroke-linecap", "round");
    arrow.setAttribute("stroke-linejoin", "round");
    arrow.innerHTML = '<path d="M7 17 17 7" /><path d="M9 7h8v8" />';

    row.appendChild(icon);
    row.appendChild(label);
    row.appendChild(value);
    row.appendChild(arrow);
    row.addEventListener("click", () => openExternal(row.getAttribute("data-url")));
    return row;
  }

  function renderAboutLinks(list) {
    const box = document.getElementById("aboutLinks");
    if (!box) return;
    box.innerHTML = "";
    (list || []).forEach((item) => box.appendChild(makeLinkRow(item)));
  }

  function applyAppMeta(app) {
    if (!app || typeof app !== "object") return;
    stateCache.app = app;
    const ver = app.version || "";
    const shortName = app.short_name || "BISTRO TRAINER";

    // 版本：状态栏底部与「关于」页同源（core/version.py 唯一事实源）
    const footerVersion = document.getElementById("footerVersion");
    const aboutVersion = document.getElementById("aboutVersion");
    if (footerVersion) footerVersion.textContent = `${shortName} ${ver}`.trim();
    if (aboutVersion) aboutVersion.textContent = ver || "—";

    const name = document.getElementById("aboutName");
    if (name && app.name) name.textContent = app.name;
    const sub = document.getElementById("aboutSub");
    if (sub && app.sub_title) sub.textContent = app.sub_title;
    const tagline = document.getElementById("aboutTagline");
    if (tagline && app.tagline) tagline.textContent = app.tagline;
    const disclaimer = document.getElementById("aboutDisclaimer");
    if (disclaimer && app.disclaimer) disclaimer.textContent = app.disclaimer;

    const sponsor = app.sponsor || {};
    const sponsorLabel = document.getElementById("sponsorLabel");
    if (sponsorLabel && sponsor.title) sponsorLabel.textContent = sponsor.title;
    const sponsorBtn = document.getElementById("btnSponsor");
    if (sponsorBtn && sponsor.title) sponsorBtn.title = sponsor.title;
    const sponsorHint = document.getElementById("sponsorHint");
    if (sponsorHint && sponsor.hint) sponsorHint.textContent = sponsor.hint;

    renderAboutLinks(app.links || []);
  }

  const btnSponsor = document.getElementById("btnSponsor");
  if (btnSponsor) {
    btnSponsor.addEventListener("click", () => {
      btnSponsor.classList.add("flash-gold");
      setTimeout(() => btnSponsor.classList.remove("flash-gold"), 260);
      const url = (stateCache.app && stateCache.app.sponsor && stateCache.app.sponsor.url) || "";
      openExternal(url);
    });
  }

  // ---------------- 顶栏按钮 ----------------
  const btnPin = document.getElementById("btnPin");
  const btnMin = document.getElementById("btnMin");
  const btnClose = document.getElementById("btnClose");
  let isTopmost = true;

  btnPin.addEventListener("click", () => {
    const next = !isTopmost;
    btnPin.classList.toggle("active", next);
    callApi("set_topmost", next).then((s) => {
      if (s) window.onBackendUpdate(s);
    });
  });
  btnMin.addEventListener("click", () => callApi("minimize_window"));
  btnClose.addEventListener("click", () => callApi("close_window"));

  // ---------------- 开关行 & 动作按钮 ----------------
  document.querySelectorAll(".control-row[data-toggle]").forEach((row) => {
    row.addEventListener("click", () => {
      const idx = parseInt(row.getAttribute("data-toggle"), 10);
      callApi("toggle_feature", idx).then((s) => {
        if (s) window.onBackendUpdate(s);
      });
    });
  });

  document.querySelectorAll(".action-btn[data-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const idx = parseInt(btn.getAttribute("data-action"), 10);
      btn.classList.add("flash-gold");
      setTimeout(() => btn.classList.remove("flash-gold"), 240);
      callApi("trigger_action", idx).then((s) => {
        if (s) window.onBackendUpdate(s);
      });
    });
  });

  const btnInstallMod = document.getElementById("btnInstallMod");
  if (btnInstallMod) {
    btnInstallMod.addEventListener("click", () => {
      btnInstallMod.classList.add("flash-gold");
      setTimeout(() => btnInstallMod.classList.remove("flash-gold"), 280);
      callApi("install_ue4ss_mod").then((s) => {
        if (s) window.onBackendUpdate(s);
      });
    });
  }

  const alphaSlider = document.getElementById("alphaSlider");
  const alphaVal = document.getElementById("alphaVal");
  let alphaTimer = null;
  if (alphaSlider) {
    alphaSlider.addEventListener("input", () => {
      const pct = parseInt(alphaSlider.value, 10);
      alphaVal.textContent = `${pct}%`;
      if (alphaTimer) clearTimeout(alphaTimer);
      alphaTimer = setTimeout(() => {
        callApi("set_overlay_alpha", pct / 100.0);
      }, 60);
    });
  }

  function updateLogFollowState() {
    const label = document.getElementById("logFollowState");
    const followBtn = document.getElementById("btnLogFollow");
    const pauseBtn = document.getElementById("btnPauseLogs");
    if (label) label.textContent = stateCache.logPaused ? "已暂停" : (stateCache.logFollow ? "跟随中" : "已停止跟随");
    if (followBtn) followBtn.classList.toggle("active", !stateCache.logPaused && stateCache.logFollow);
    if (pauseBtn) pauseBtn.classList.toggle("active", stateCache.logPaused);
    if (pauseBtn) pauseBtn.textContent = stateCache.logPaused ? "继续" : "暂停";
  }

  const btnPauseLogs = document.getElementById("btnPauseLogs");
  if (btnPauseLogs) {
    btnPauseLogs.addEventListener("click", () => {
      stateCache.logPaused = !stateCache.logPaused;
      if (!stateCache.logPaused) {
        stateCache.lastLogVersion = -1;  // 恢复时强制重绘一次
        stateCache.logFollow = true;
      }
      updateLogFollowState();
    });
  }

  const btnLogFollow = document.getElementById("btnLogFollow");
  if (btnLogFollow) {
    btnLogFollow.addEventListener("click", () => {
      stateCache.logFollow = true;
      stateCache.logPaused = false;
      stateCache.lastLogVersion = -1;
      const box = document.getElementById("logBox");
      if (box) box.scrollTop = box.scrollHeight;
      updateLogFollowState();
    });
  }

  const logScrollBox = document.getElementById("logBox");
  if (logScrollBox) {
    logScrollBox.addEventListener("scroll", () => {
      if (!stateCache.logFollow) return;
      const gap = logScrollBox.scrollHeight - logScrollBox.scrollTop - logScrollBox.clientHeight;
      if (gap > 28) {
        stateCache.logFollow = false;
        updateLogFollowState();
      }
    });
  }

  const btnClearLogs = document.getElementById("btnClearLogs");
  if (btnClearLogs) {
    btnClearLogs.addEventListener("click", () => {
      callApi("clear_logs").then((s) => {
        stateCache.lastLogVersion = -1;
        if (s) window.onBackendUpdate(s);
      });
    });
  }
  updateLogFollowState();

  // ---------------- 11 结局渲染（推荐顺序 / 成就编号 双视图）----------------
  function endingView() {
    return stateCache.endingView === "number" ? "number" : "recommend";
  }

  function selectEndingByKey(key) {
    callApi("select_ending", key).then((s) => {
      if (s) window.onBackendUpdate(s);
    });
  }

  function makeEndingCard(item, progress, currentKey, nextKey) {
    const card = document.createElement("div");
    card.className = "ending-card";
    card.setAttribute("data-key", item.key);

    const top = document.createElement("div");
    top.className = "ending-top";

    const title = document.createElement("div");
    title.className = "ending-title";
    const badge = document.createElement("span");
    badge.className = "order-badge";
    if (endingView() === "recommend" && item.order) {
      badge.textContent = `推荐 #${item.order}`;
    } else {
      const m = String(item.title).match(/^(\d+)/);
      badge.textContent = m ? `#${m[1]}` : "—";
    }
    title.appendChild(badge);
    title.appendChild(document.createTextNode(" " + item.title));

    const right = document.createElement("div");
    right.className = "ending-right";
    const modeChip = document.createElement("span");
    modeChip.className = "mode-chip";
    modeChip.textContent = item.mode_label || item.mode;
    right.appendChild(modeChip);

    if (item.key !== "00_free_mode") {
      const lbl = document.createElement("label");
      lbl.className = "done-check";
      lbl.addEventListener("click", (ev) => ev.stopPropagation());
      const chk = document.createElement("input");
      chk.type = "checkbox";
      chk.checked = Boolean(progress[item.key]);
      chk.addEventListener("change", () => {
        callApi("toggle_ending_done", item.key).then((s) => {
          if (s) window.onBackendUpdate(s);
        });
      });
      const sp = document.createElement("span");
      sp.textContent = "已解锁";
      lbl.appendChild(chk);
      lbl.appendChild(sp);
      right.appendChild(lbl);
    }

    top.appendChild(title);
    top.appendChild(right);
    card.appendChild(top);

    if (item.key === nextKey) {
      card.classList.add("is-next");
      const nextTag = document.createElement("span");
      nextTag.className = "next-recommend-tag";
      nextTag.textContent = "★ 推荐下一步";
      top.appendChild(nextTag);
    }

    if (item.out_hint && endingView() === "recommend") {
      const hint = document.createElement("div");
      hint.className = "ending-hint";
      hint.textContent = "局外提示：" + item.out_hint;
      card.appendChild(hint);
    }

    const stepsBox = document.createElement("div");
    stepsBox.className = "ending-steps";
    (item.steps || []).forEach((line) => {
      const p = document.createElement("div");
      p.textContent = line;
      stepsBox.appendChild(p);
    });
    if (item.highlight_words && item.highlight_words.length) {
      const kwWrap = document.createElement("div");
      kwWrap.className = "kw-chips";
      item.highlight_words.forEach((kw) => {
        const c = document.createElement("span");
        c.className = "kw-chip";
        c.textContent = `自动高亮: ${kw}`;
        kwWrap.appendChild(c);
      });
      stepsBox.appendChild(kwWrap);
    }
    card.appendChild(stepsBox);

    card.addEventListener("click", () => selectEndingByKey(item.key));
    return card;
  }

  function renderEndingsList(endings, progress, currentKey, nextKey, stageMeta) {
    const container = document.getElementById("endingList");
    if (!container) return;
    stateCache.endings = endings || [];
    stateCache.progress = progress || {};
    if (stageMeta) stateCache.stageMeta = stageMeta;
    const list = stateCache.endings;
    if (!list.length) return;

    container.innerHTML = "";
    const view = endingView();

    if (view === "recommend" && stateCache.stageMeta) {
      const stages = Object.keys(stateCache.stageMeta)
        .map(Number)
        .sort((a, b) => a - b);
      stages.forEach((stageNum) => {
        const meta = stateCache.stageMeta[stageNum] || {};
        const stageItems = list.filter(
          (it) => it.key !== "00_free_mode" && Number(it.stage) === stageNum
        );
        if (!stageItems.length) return;
        const group = document.createElement("div");
        group.className = "stage-group";
        const head = document.createElement("div");
        head.className = "stage-head";
        const nameEl = document.createElement("span");
        nameEl.className = "stage-name";
        nameEl.textContent = meta.name || "阶段 " + stageNum;
        const subEl = document.createElement("span");
        subEl.className = "stage-sub";
        subEl.textContent = meta.sub || "";
        head.appendChild(nameEl);
        head.appendChild(subEl);
        group.appendChild(head);
        stageItems
          .slice()
          .sort((a, b) => (a.order || 0) - (b.order || 0))
          .forEach((item) => group.appendChild(makeEndingCard(item, progress, currentKey, nextKey)));
        container.appendChild(group);
      });
    } else {
      list.slice()
        .sort((a, b) => {
          const na = parseInt((String(a.title).match(/^(\d+)/) || [])[1] || "99", 10);
          const nb = parseInt((String(b.title).match(/^(\d+)/) || [])[1] || "99", 10);
          return na - nb;
        })
        .forEach((item) => container.appendChild(makeEndingCard(item, progress, currentKey, nextKey)));
    }
  }

  function setToggleVisual(id, on) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.toggle("on", Boolean(on));
    const txt = el.querySelector(".pill-text");
    if (txt) txt.textContent = on ? "ON" : "OFF";
  }

  function fmtNum(v) {
    return v === null || v === undefined ? "?" : String(v);
  }

  // ---------------- 后端增量更新入口 ----------------
  window.onBackendUpdate = function onBackendUpdate(data) {
    if (!data) return;
    if (typeof data.version === "number") {
      stateCache.lastVersion = data.version;
    }
    // 版本号与「关于」内容只在变化时重渲染一次，避免 250ms 轮询重建 DOM
    const appSig = data.app ? `${data.app.version || ""}|${(data.app.links || []).length}` : "";
    if (appSig && appSig !== stateCache.appSig) {
      stateCache.appSig = appSig;
      applyAppMeta(data.app);
    }
    // 记住当前路线与下一推荐，供视图切换/一键设当前使用
    if (data.current_ending) stateCache.current_ending = data.current_ending;
    if (typeof data.next_recommend_key === "string") {
      stateCache.next_recommend_key = data.next_recommend_key;
    }

    // 1. 顶栏连接胶囊
    const connPill = document.getElementById("connPill");
    const connText = document.getElementById("connText");
    if (connPill && connText) {
      connPill.classList.remove("connected", "ocr");
      const ocrOn = data.ocr_disabled === false;
      if (data.bridge_connected) {
        connPill.classList.add("connected");
        connText.textContent = data.window_connected
          ? (ocrOn ? "游戏已连接 · UE4SS + OCR" : "游戏已连接 · UE4SS")
          : "UE4SS 已就绪";
      } else if (data.window_connected) {
        if (ocrOn) connPill.classList.add("ocr");
        connText.textContent = ocrOn ? "游戏已连接 · OCR 已启用" : "游戏已连接 · 模板匹配";
      } else {
        connText.textContent = "等待游戏启动";
      }
    }

    // 2. 置顶图钉状态
    if (typeof data.topmost === "boolean") {
      isTopmost = data.topmost;
      btnPin.classList.toggle("active", isTopmost);
      btnPin.title = isTopmost ? "已置顶（点击取消置顶）" : "未置顶（点击置顶窗口）";
    }

    // 3. 酒桌实时情报
    const cups = data.cups || [null, null, null];
    const cupTxt = `左 ${fmtNum(cups[0])}°  |  中 ${fmtNum(cups[1])}°  |  右 ${fmtNum(cups[2])}°`;
    const intelCups = document.getElementById("intelCups");
    if (intelCups && intelCups.textContent !== cupTxt) {
      intelCups.textContent = cupTxt;
    }

    const fStr = `${fmtNum(data.femme_cur)}/${fmtNum(data.femme_max)}`;
    const yStr = `${fmtNum(data.player_cur)}/${fmtNum(data.player_max)}`;
    const drunkTxt = `${fStr}  ·  ${yStr}`;
    const intelDrunk = document.getElementById("intelDrunk");
    if (intelDrunk && intelDrunk.textContent !== drunkTxt) {
      intelDrunk.textContent = drunkTxt;
    }

    const done = data.unlocked_count || 0;
    const total = data.total_endings || 11;
    // 去违和化：00 自由模式不显示误导性的 (1/11) 进度计数；
    // 仅选中 01~11 具体结局时才显示「结局 #NN · 进度 x/11」。
    let endTxt;
    if (data.is_free_mode || data.current_ending === "00_free_mode") {
      const fm = data.free_mode || {};
      endTxt = fm.short_title || data.ending_title || "00. 自由模式 · 常规核爆推图";
    } else {
      const num = String(data.current_ending || "").match(/^(\d+)/);
      const tag = num ? `结局 #${num[1]}` : "当前结局";
      endTxt = `${tag} · 进度 ${done}/${total}`;
    }
    const intelEnding = document.getElementById("intelEnding");
    if (intelEnding && intelEnding.textContent !== endTxt) {
      intelEnding.textContent = endTxt;
    }

    // 生效策略单独成行显示：切换路线后一眼可辨，杜绝"绿勾=已解锁"误判为未切换
    const modeTxt = data.current_mode_label || data.current_mode || "—";
    const intelMode = document.getElementById("intelMode");
    if (intelMode && intelMode.textContent !== modeTxt) {
      intelMode.textContent = modeTxt;
    }
    // 严格超醉徽章：该开关只约束「梵」，自爆灌穿路线目标是「自己」，
    // 所以自爆路线改显示「自爆线」而不是一个看着像关掉的 OFF。
    const strictChip = document.getElementById("intelStrict");
    if (strictChip) {
      const on = Boolean(data.strict_super_drunk);
      const selfBomb = Boolean(data.self_super_target);
      if (selfBomb) {
        const tgt = data.self_bomb_target;
        strictChip.textContent = tgt ? `自爆线 ≥${tgt}（自己超醉）` : "自爆灌穿（自己超醉）";
        strictChip.classList.add("on");
        strictChip.title = "甜心已死：需要你自己一口喝到 ≥ 自身上限+11；严格超醉开关只针对梵，故为 OFF";
      } else {
        strictChip.textContent = on ? "严格超醉(防梵普通胜) ON" : "严格超醉(防梵普通胜) OFF";
        strictChip.classList.toggle("on", on);
        strictChip.title = "开启后禁止把梵喂进 上限~上限+10 的普通胜区，必须 ≥上限+11 才算超醉斩杀";
      }
    }

    const coinStr = fmtNum(data.coins);
    const intelCoins = document.getElementById("intelCoins");
    const cheatCoins = document.getElementById("cheatCoins");
    if (intelCoins) intelCoins.textContent = coinStr;
    if (cheatCoins) cheatCoins.textContent = coinStr;

    // OCR 真实运行态：区分「开关说禁用」与「模型真的加载了」，杜绝诈尸错觉
    const intelOcr = document.getElementById("intelOcr");
    if (intelOcr) {
      const st = data.ocr_stat || {};
      const loaded = st.loaded === true;
      const disabled = data.ocr_disabled !== false;
      const txt = loaded
        ? `已加载模型 · 命中 ${fmtNum(st.hit)} / 未命中 ${fmtNum(st.miss)}`
        : disabled
          ? "未加载 · 极速模式"
          : "开关已开，等待首次识别加载";
      if (intelOcr.textContent !== txt) intelOcr.textContent = txt;
      intelOcr.classList.toggle("alert", loaded || !disabled);
      intelOcr.classList.toggle("neutral", !loaded && disabled);
    }

    // 4. 开关状态同步
    const t = data.toggles || {};
    [1, 2, 3, 4, 5, 8, 9].forEach((n) => {
      setToggleVisual(`toggle-${n}`, Boolean(t[String(n)] ?? t[n]));
    });
    setToggleVisual("toggle-8-dup", Boolean(t["8"] ?? t[8]));

    // 5. 当前动作横幅（变化时微淡入）
    const actionBanner = document.getElementById("actionBannerText");
    if (actionBanner && data.current_action && data.current_action !== stateCache.lastAction) {
      stateCache.lastAction = data.current_action;
      actionBanner.classList.add("fade-swap");
      setTimeout(() => {
        actionBanner.textContent = data.current_action;
        actionBanner.classList.remove("fade-swap");
      }, 90);
    }

    // 6. 11 结局路线与进度
    const progText = document.getElementById("endingProgressText");
    const progFill = document.getElementById("endingProgressFill");
    if (progText) progText.textContent = `${done} / ${total}`;
    if (progFill) progFill.style.width = `${Math.round((done / Math.max(1, total)) * 100)}%`;
    renderEndingsList(
      data.endings, data.progress || {}, data.current_ending,
      data.next_recommend_key || "", data.stage_meta || null
    );
    // 快捷推荐状态条
    const qrProgress = document.getElementById("qrProgress");
    if (qrProgress) qrProgress.textContent = `${done}/${total}`;
    const qrNext = document.getElementById("qrNext");
    if (qrNext) qrNext.textContent = data.next_recommend_title || "—";
    // 对局代打页下拉框：路径切换后保持同步
    const sel = document.getElementById("endingSelect");
    if (sel) {
      if (!sel.options.length && data.endings && data.endings.length) {
        // 分组 1：沙盒 / 常规推图（00 自由模式，固定超醉核爆胜）
        const fm = data.free_mode || {};
        const gSandbox = document.createElement("optgroup");
        gSandbox.label = "沙盒 / 常规推图";
        const freeOpt = document.createElement("option");
        freeOpt.value = "00_free_mode";
        freeOpt.textContent = "00. 自由模式 (常规核爆推图) [超醉核爆]";
        gSandbox.appendChild(freeOpt);
        sel.appendChild(gSandbox);

        // 分组 2：11 结局路线，按推荐顺序排序，附简短策略标签
        const gEndings = document.createElement("optgroup");
        gEndings.label = "11 结局路线（按推荐顺序）";
        const sorted = data.endings.slice().sort(
          (a, b) => (a.order || 99) - (b.order || 99)
        );
        sorted.forEach((it) => {
          const opt = document.createElement("option");
          opt.value = it.key;
          const tag = it.strategy_tag || "";
          opt.textContent = `${it.title}${tag ? " [" + tag + "]" : ""}`;
          gEndings.appendChild(opt);
        });
        sel.appendChild(gEndings);
      }
      if (data.current_ending) sel.value = data.current_ending;
    }
    // 生效策略要点（对局代打页）
    const intelNote = document.getElementById("intelStrategyNote");
    if (intelNote) {
      const strictTxt = data.strict_super_drunk ? "｜严格超醉=ON" : "";
      const note = (data.strategy_note || "—") + strictTxt;
      if (intelNote.textContent !== note) intelNote.textContent = note;
    }

    // 7. 快捷修改 & 浮窗页状态
    const cheatBridgeState = document.getElementById("cheatBridgeState");
    if (cheatBridgeState) {
      cheatBridgeState.textContent = data.ue4ss_status_text || "未知";
    }
    const ov = data.overlay_status || {};
    const hudPen = document.getElementById("hudPenetrate");
    const calPen = document.getElementById("calloutPenetrate");
    if (hudPen) hudPen.textContent = ov.hud_click_through ? "已启用 (WS_EX_TRANSPARENT)" : "待初始化";
    if (calPen) calPen.textContent = ov.callout_click_through ? "已启用 (WS_EX_TRANSPARENT)" : "待初始化";
    const ovKw = document.getElementById("overlayKeywords");
    if (ovKw) {
      const kws = data.highlight_words || [];
      ovKw.textContent = kws.length ? kws.join(" / ") : "无";
    }

    // 8. 日志流：以后端 log_version 为准。旧实现用 logs.length 判断，后端环形裁剪到
    // 固定条数后 length 不再变化 → 前端永久停止重绘，看起来像“日志自己停了”。
    const logs = data.logs || [];
    const logBox = document.getElementById("logBox");
    const logVersion = typeof data.log_version === "number" ? data.log_version : null;
    const logChanged = logVersion === null
      ? logs.length !== stateCache.lastLogCount
      : logVersion !== stateCache.lastLogVersion;
    if (logBox && logChanged) {
      stateCache.lastLogCount = logs.length;
      if (logVersion !== null) stateCache.lastLogVersion = logVersion;
      if (!stateCache.logPaused) {
        const nearBottom = stateCache.logFollow
          || (logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight) < 28;
        const keep = logs.slice(-400);
        const frag = document.createDocumentFragment();
        keep.forEach((line) => {
          const div = document.createElement("div");
          div.className = "log-line";
          div.textContent = line;
          frag.appendChild(div);
        });
        logBox.replaceChildren(frag);
        while (logBox.childElementCount > 400) {
          logBox.removeChild(logBox.firstChild);
        }
        if (nearBottom) {
          logBox.scrollTop = logBox.scrollHeight;
          stateCache.logFollow = true;
        } else {
          stateCache.logFollow = false;
        }
        updateLogFollowState();
      }
    }
  };

  let bootstrapped = false;
  let pollInFlight = false;
  let pollTimer = null;

  function startPolling() {
    if (pollTimer) return;
    pollTimer = setInterval(() => {
      if (pollInFlight) return;
      pollInFlight = true;
      callApi("poll_state", stateCache.lastVersion)
        .then((data) => {
          if (data) window.onBackendUpdate(data);
        })
        .catch(() => {})
        .finally(() => {
          pollInFlight = false;
        });
    }, 250);
  }

  function bootstrap() {
    if (bootstrapped) return;
    bootstrapped = true;
    switchPage(0);
    callApi("get_initial_state").then((data) => {
      if (data) window.onBackendUpdate(data);
    });
    startPolling();
  }

  // ---------------- 结局路线视图切换 / 下拉 / 一键设当前 ----------------
  document.querySelectorAll(".view-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".view-tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      stateCache.endingView = tab.getAttribute("data-view") || "recommend";
      // 强制重绘当前列表
      renderEndingsList(
        stateCache.endings, stateCache.progress, stateCache.current_ending,
        stateCache.next_recommend_key || "", stateCache.stageMeta || null
      );
    });
  });

  const endingSelect = document.getElementById("endingSelect");
  if (endingSelect) {
    endingSelect.addEventListener("change", (ev) => {
      const key = ev.target.value;
      if (key) selectEndingByKey(key);
    });
  }

  const qrSetCurrent = document.getElementById("qrSetCurrent");
  if (qrSetCurrent) {
    qrSetCurrent.addEventListener("click", () => {
      const key = stateCache.next_recommend_key;
      if (key) selectEndingByKey(key);
    });
  }

  window.addEventListener("pywebviewready", bootstrap);
  if (window.pywebview && window.pywebview.api) {
    bootstrap();
  }
})();
