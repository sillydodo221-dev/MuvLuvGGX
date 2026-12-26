  // Public portable edition. Keep acknowledgement local to this user and version.
  const notes = {
    "zh-CN": ["更新公告", "实跑时持续监看", "预览使用原始 720p 画面，帧率独立于脚本取帧间隔。冷启动最长等待 3 分钟。", "每日任务", "修复暗色领取按钮误判和强化入口识别。四项补做默认关闭，仅在确认未完成时执行，本轮已尝试的任务会跳过。", "公开版说明", "本工具为非官方项目。包内不含游戏截图模板和角色头像，部分导航、战斗及约会识别可能受限。实跑前请先用观察模式核对设备。", "本版本不再提示", "进入工作台"],
    "zh-TW": ["更新公告", "執行期間持續監看", "預覽使用原始 720p，幀率獨立於腳本。冷啟動最多等待 3 分鐘。", "每日任務", "修正領取和強化判斷。四項補做預設關閉，僅在確認未完成時執行。", "公開版說明", "非官方工具，未附遊戲截圖範本與角色頭像。部分導覽、戰鬥及約會辨識可能受限。請先使用觀察模式核對裝置。", "此版本不再提示", "進入工作台"],
    "en-US": ["What’s new", "Live preview", "Native 720p preview runs independently of script timing. Cold starts can take up to three minutes.", "Daily tasks", "Improved reward and upgrade checks. Four optional tasks run only for verified incomplete objectives.", "Public edition", "Unofficial tool. Game templates and portraits are excluded. Navigation, battle and date recognition may be limited. Check the device in Observe first.", "Hide for this version", "Open Studio"],
    "ja-JP": ["更新のお知らせ", "ライブ表示", "実行中も720pで独立して更新します。起動待ちは最長3分です。", "デイリー", "報酬・強化判定を修正。未完了を確認した場合のみ、選択したタスクを補います。", "公開版について", "非公式ツールです。ゲーム画像とキャラクターアイコンは含まれず、移動・戦闘・デートの認識に制限があります。先に観察モードで端末を確認してください。", "この版では再表示しない", "開く"],
    "ko-KR": ["업데이트 안내", "실시간 화면", "실행 중에도 720p 미리보기가 독립적으로 갱신됩니다. 최대 3분 동안 시작을 기다립니다.", "일일 임무", "보상과 강화 인식을 개선했습니다. 선택한 작업은 미완료 확인 후에만 실행합니다.", "공개 버전 안내", "비공식 도구입니다. 게임 이미지와 캐릭터 아이콘이 없어 이동, 전투 및 데이트 인식이 제한될 수 있습니다. 먼저 관찰 모드로 기기를 확인하세요.", "이 버전에서 다시 보지 않기", "시작"]
  };
  const release = document.createElement("dialog");
  release.id = "releaseNotes";
  release.setAttribute("aria-labelledby","newsTitle");
  release.innerHTML = `<small>MUVSTUDIO　 /　 v${boot.version}</small><h2 id="newsTitle"></h2>
    <section><b></b><p></p><b></b><p></p><b></b><p></p></section>
    <footer><label><input type="checkbox"><span></span></label><button autofocus></button></footer>`;
  document.body.appendChild(release);
  const tag = document.getElementById("versionTag");
  const check = release.querySelector("input");
  function showNews(){
    const labels = notes[state.lang] || notes["en-US"];
    release.querySelectorAll("h2,b,p,span,button").forEach((el,i)=>el.textContent=labels[i]);
    release.showModal();
  }
  tag.onclick=showNews;
  tag.title=notes[state.lang]?.[0] || "Release notes";
  release.querySelector("button").onclick=async()=>{
    try { await api.set_release_seen(check.checked); } finally { release.close(); }

  };
  release.onkeydown=ev=>ev.stopPropagation();
  check.checked=boot.release_seen;
  if(!boot.release_seen)showNews();

