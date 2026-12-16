/* Fandom & Music IP Business Trend News — 데일리 모니터링 화면 */
(() => {
  "use strict";

  const SECTIONS = [
    ["own", "bemyfriends & Dreamus Company", "자사"],
    ["fandom_music", "Fandom & Music IP business", "팬덤 & 뮤직 IP 비즈니스"],
    ["ent_content", "Entertainment & Contents IP business", "엔터테인먼트 & 콘텐츠 IP 비즈니스"],
    ["ai_tech", "AI & Tech business", "AI & 테크"],
  ];
  const SUB_ORDER = {
    own: ["own"],
    fandom_music: ["fan_platform", "music_platform", "global_music", "music_ai_rights"],
    ent_content: ["fandom_commerce", "ent_biz", "ent_market", "live_ticket", "virtual_ai", "video_platform"],
    ai_tech: ["ai_tech"],
  };
  // 섹션 안 소분류 이름(화면에만 표시, 메일 복사 형식에는 넣지 않음)
  const SUB_LABEL = {
    fan_platform: "팬덤 플랫폼·팬 비즈니스", music_platform: "국내 음원 플랫폼",
    global_music: "해외 음악 산업", music_ai_rights: "음악 AI",
    fandom_commerce: "팬덤 커머스", ent_biz: "엔터사 사업", ent_market: "산업 분석·제도·저작권",
    live_ticket: "공연·티켓", virtual_ai: "버추얼·AI 아티스트", video_platform: "유튜브·OTT",
  };
  const SAMPLE = window.__SAMPLE__ || null;
  const REVIEW = location.hash.replace("#", "") === "review";

  const $ = (s, el = document) => el.querySelector(s);
  const state = {
    index: null, cache: {}, mode: "day", day: null, from: null, to: null,
    q: "", withHeader: true, picked: new Set(), tab: "news", removed: {}, trash: false,
  };

  // ── 저장(개인 브라우저 편의 기능) ──────────────
  const store = {
    get(k, d) { try { const v = localStorage.getItem("fmn:" + k); return v ? JSON.parse(v) : d; } catch { return d; } },
    set(k, v) { try { localStorage.setItem("fmn:" + k, JSON.stringify(v)); } catch { /* 무시 */ } },
  };
  state.picked = new Set(store.get("picked", []));
  state.withHeader = store.get("withHeader", true);
  // 삭제(숨김)한 기사: 이 브라우저에만 저장되며 원본 데이터는 바뀌지 않음. url → 삭제 당시 정보
  state.removed = store.get("removed", {});
  function saveRemoved() {
    const rows = Object.entries(state.removed).sort((a, b) => (a[1].ts || 0) - (b[1].ts || 0));
    state.removed = Object.fromEntries(rows.slice(-500));   // 너무 쌓이지 않게 최근 500건
    store.set("removed", state.removed);
  }
  // 삭제를 저장소에 기록하기까지 기다리는 시간(그 안에 되살리면 기록하지 않음)과 대기 목록
  const UNDO_MS = 6500;
  state.pending = new Map();
  // 삭제를 저장소에 기록할 때 쓰는 GitHub 주소(Pages 주소에서 읽고, 안 되면 기본값)
  const GH = {
    owner: location.hostname.endsWith(".github.io") ? location.hostname.split(".")[0] : "yeogreenji",
    repo: location.hostname.endsWith(".github.io") ? (location.pathname.split("/")[1] || "fandom-news") : "fandom-news",
    branch: "main",
  };

  // ── 데이터 ───────────────────────────────────
  async function loadIndex() {
    if (SAMPLE) return { dates: Object.keys(SAMPLE.days).sort().reverse(), updated: SAMPLE.updated };
    const r = await fetch("data/index.json", { cache: "no-store" });
    if (!r.ok) throw new Error("index.json을 불러오지 못했습니다");
    return r.json();
  }
  async function loadDay(d) {
    if (state.cache[d]) return state.cache[d];
    let data;
    if (SAMPLE) data = SAMPLE.days[d];
    else {
      const r = await fetch(`data/days/${d}.json`, { cache: "no-store" });
      data = r.ok ? await r.json() : { date: d, items: [], excluded: [] };
    }
    state.cache[d] = data;
    return data;
  }
  function datesInView() {
    const all = state.index.dates;
    if (state.mode === "day") return [state.day];
    return all.filter(d => d >= state.from && d <= state.to);
  }

  // ── 포맷 ─────────────────────────────────────
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const md = s => esc(s).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  const plain = s => String(s ?? "").replace(/\*\*(.+?)\*\*/g, "$1");
  const dotDate = d => { const [y, m, dd] = d.split("-"); return `${+y}.${+m}.${+dd}`; };
  const fmtW = iso => { const d = iso.slice(0, 10); return `${+d.slice(5, 7)}.${+d.slice(8, 10)}(${shortDow(d)}) ${iso.slice(11, 16)}`; };
  const shortDow = d => "일월화수목금토"[new Date(d + "T00:00:00+09:00").getDay()];

  function sortItems(items) {
    return items.slice().sort((a, b) => {
      const sa = SUB_ORDER[a.section] || [], sb = SUB_ORDER[b.section] || [];
      return (sa.indexOf(a.subsection) - sb.indexOf(b.subsection))
        || ((b.importance || 3) - (a.importance || 3))
        || String(a.pub_date).localeCompare(String(b.pub_date));
    });
  }

  function matchQ(it) {
    if (!state.q) return true;
    const q = state.q.toLowerCase();
    return (it.title + " " + it.press + " " + it.summary).toLowerCase().includes(q);
  }

  // 같은 시리즈 기획이 2건 이상이면 [추가] 블록으로 모음
  function splitSeries(items) {
    const groups = {};
    for (const it of items) if (it.series) (groups[it.series.name] ||= []).push(it);
    const series = Object.entries(groups).filter(([, v]) => v.length >= 2)
      .map(([name, v]) => { const presses = [...new Set(v.map(i => i.press))];
        return { name, press: presses.join("·"), mixed: presses.length > 1, items: v.sort((a, b) => a.series.no - b.series.no) }; });
    const inSeries = new Set(series.flatMap(s => s.items.map(i => i.url)));
    return { rest: items.filter(i => !inSeries.has(i.url)), series };
  }

  // ── 렌더링 ───────────────────────────────────
  async function render() {
    const dates = datesInView();
    const days = await Promise.all(dates.map(loadDay));
    const seen = new Set();
    let items = [];
    days.forEach((d, i) => {
      for (const it of d.items || []) {
        if (seen.has(it.url)) continue;
        seen.add(it.url);
        it._day = d.date || dates[i];   // 삭제를 저장소에 기록할 때 어느 날짜 파일을 고칠지 알기 위한 표시
        items.push(it);
      }
    });
    const removedRows = items.filter(i => state.removed[i.url]);
    // 저장소에 기록된 삭제(다른 화면·다른 날 삭제분)도 ‘삭제한 기사’에 보여 준다
    const rowUrls = new Set(removedRows.map(r => r.url));
    days.forEach((d, i) => {
      for (const it of d.removed || []) {
        if (rowUrls.has(it.url)) continue;
        rowUrls.add(it.url);
        removedRows.push({ ...it, _day: d.date || dates[i], _repo: true });
      }
    });
    items = items.filter(i => !state.removed[i.url]).filter(matchQ);
    const excluded = days.flatMap(d => d.excluded || []);
    const { rest, series } = splitSeries(items);
    state.view = { rest, series, items, excluded, dates, removedRows };

    renderRail();
    renderPeriod(dates);
    const main = $("#main");
    main.innerHTML = "";
    updateTrashBtn();
    if (state.trash) { main.append(renderTrash(removedRows)); updateCopy(); return; }
    if (state.tab === "excluded") { main.append(renderExcluded(excluded)); updateCopy(); return; }

    for (const [key, en, ko] of SECTIONS) {
      const list = sortItems(rest.filter(i => i.section === key));
      const sec = document.createElement("section");
      sec.className = "sec " + key; sec.id = "sec-" + key;
      sec.innerHTML = `<header><h2>[${esc(en)}]</h2><span class="ko">${esc(ko)}</span><span class="count">${list.length}건</span></header>`;
      if (!list.length) sec.insertAdjacentHTML("beforeend", `<p class="empty">해당 기간에 클리핑된 기사가 없습니다.</p>`);
      let curSub = null;
      for (const it of list) {
        const label = SUB_LABEL[it.subsection];
        if (label && it.subsection !== curSub) {
          const h = document.createElement("h3");
          h.className = "subhead";
          h.textContent = label;
          sec.append(h);
        }
        curSub = it.subsection;
        sec.append(renderItem(it));
      }
      main.append(sec);
    }
    if (series.length) {
      const sec = document.createElement("section");
      sec.className = "sec series"; sec.id = "sec-series";
      sec.innerHTML = `<header><h2>[추가]</h2><span class="ko">시리즈 기획</span><span class="count">${series.length}개 시리즈</span></header>`;
      for (const s of series) {
        const box = document.createElement("div");
        box.className = "item";
        const allPicked = s.items.every(i => state.picked.has(i.url));
        box.innerHTML = `<input type="checkbox" id="pk-series-${esc(s.name)}" aria-label="시리즈 선택" ${allPicked ? "checked" : ""}>
          <div><h3>${esc(s.press)} 시리즈 기획 · ${esc(s.name)}</h3>
          <ol>${s.items.map(i => `<li><a href="${esc(i.url)}" target="_blank" rel="noopener">${esc(i.title)}</a>${s.mixed ? ` [${esc(i.press)}]` : ""} <button class="del" type="button" data-url="${esc(i.url)}" title="이 기사를 목록에서 삭제">삭제</button></li>`).join("")}</ol></div>`;
        box.querySelectorAll(".del").forEach(b => b.addEventListener("click", () => {
          const it = s.items.find(i => i.url === b.dataset.url); if (it) removeItem(it);
        }));
        box.querySelector("input").addEventListener("change", e => {
          s.items.forEach(i => e.target.checked ? state.picked.add(i.url) : state.picked.delete(i.url));
          savePicked(); box.classList.toggle("picked", e.target.checked); updateCopy();
        });
        if (allPicked) box.classList.add("picked");
        sec.append(box);
      }
      main.append(sec);
    }
    updateCopy();
  }

  function renderItem(it) {
    const el = document.createElement("article");
    el.className = "item" + (state.picked.has(it.url) ? " picked" : "");
    const tags = (it.tags || []).map(t => `<span class="chip${/보도자료|미확보/.test(t) ? " warn" : ""}">${esc(t)}</span>`).join("");
    el.innerHTML = `
      <input type="checkbox" id="pk-${esc(it.id)}" aria-label="메일에 넣기" ${state.picked.has(it.url) ? "checked" : ""}>
      <div>
        <h3><a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.title)}</a></h3>
        <div class="meta"><span>[${esc(it.press)}]</span><span>–</span><time>${esc(it.date_label)}</time>${tags}<button class="del" type="button" title="이 기사를 목록에서 삭제">삭제</button></div>
        <p class="sum">${md(it.summary)}</p>
        ${REVIEW && it.reason ? `<p class="why">판정: ${esc(it.reason)} · 중요도 ${it.importance}</p>` : ""}
      </div>`;
    el.querySelector("input").addEventListener("change", e => {
      e.target.checked ? state.picked.add(it.url) : state.picked.delete(it.url);
      el.classList.toggle("picked", e.target.checked);
      savePicked(); updateCopy();
    });
    el.querySelector(".del").addEventListener("click", () => removeItem(it));
    return el;
  }

  function removeItem(it) {
    state.removed[it.url] = { title: it.title, press: it.press, date_label: it.date_label, section: it.section, ts: Date.now() };
    state.picked.delete(it.url);
    saveRemoved(); savePicked();
    render();
    // GitHub 저장 키가 등록돼 있으면, ‘되살리기’ 시간이 지난 뒤 저장소에도 기록한다(모든 화면에서 사라지고 다음 수집 때도 안 들어옴)
    const token = store.get("ghToken", "");
    if (token) state.pending.set(it.url, setTimeout(() => { state.pending.delete(it.url); commitDelete(it, token); }, UNDO_MS));
    toast(`삭제했습니다: ${it.title.length > 28 ? it.title.slice(0, 28) + "…" : it.title}`, "되살리기", () => restoreItems([it.url]));
  }
  async function restoreItems(urls) {
    urls.forEach(u => { const t = state.pending.get(u); if (t) { clearTimeout(t); state.pending.delete(u); } });
    const committed = store.get("committed", {});
    const rows = state.view.removedRows || [];
    // 저장소에 이미 기록된 삭제는 저장소에서도 되돌려야 한다
    const byDay = {};
    for (const u of urls) {
      const row = rows.find(r => r.url === u);
      const day = committed[u] || (row && row._repo && row._day);
      if (day) (byDay[day] ||= []).push(u);
    }
    if (Object.keys(byDay).length) {
      const token = store.get("ghToken", "");
      if (!token) return toast("저장소에 기록된 삭제라서, 되살리려면 ‘삭제 저장 설정’에서 키를 등록해야 해요.");
      try {
        for (const [day, list] of Object.entries(byDay)) {
          await ghEditDay(day, data => {
            let changed = false;
            for (const u of list) {
              const i = (data.removed || []).findIndex(x => x.url === u);
              if (i < 0) continue;
              const [row] = data.removed.splice(i, 1);
              delete row.removed_at;
              data.items.push(row);
              data.excluded = (data.excluded || []).filter(x => !(x.url === u && x.stage === "수동 삭제"));
              changed = true;
            }
            if (changed) data.stats = { ...(data.stats || {}), kept: data.items.length };
            return changed;
          }, `삭제 되살리기 ${list.length}건`, token);
          list.forEach(u => {
            delete committed[u];
            // 사이트가 새로 배포되기 전에도 바로 보이도록 화면에 올려 둔 데이터도 같이 고친다
            const c = state.cache[day];
            const i = c ? (c.removed || []).findIndex(x => x.url === u) : -1;
            if (i >= 0) { const [row] = c.removed.splice(i, 1); delete row.removed_at; c.items.push(row); }
          });
        }
        store.set("committed", committed);
      } catch (e) { return toast("저장소에서 되살리지 못했습니다(" + e.message + ")."); }
    }
    urls.forEach(u => { delete state.removed[u]; });
    saveRemoved(); render();
    toast(urls.length === 1 ? "되살렸습니다." : `${urls.length}건 되살렸습니다.`);
  }

  async function commitDelete(it, token) {
    try {
      const done = await ghEditDay(it._day, data => {
        const i = (data.items || []).findIndex(x => x.url === it.url);
        if (i < 0) return false;
        const [row] = data.items.splice(i, 1);
        (data.removed ||= []).push({ ...row, removed_at: new Date().toISOString() });
        (data.excluded ||= []).push({
          title: row.title, url: row.url, press: row.press, pub_date: row.pub_date, section: row.section,
          stage: "수동 삭제", reason: "화면에서 삭제함",
        });
        data.stats = { ...(data.stats || {}), kept: data.items.length };
        return true;
      }, `수동 삭제: ${String(it.title).slice(0, 40)}`, token);
      const c = store.get("committed", {}); c[it.url] = it._day; store.set("committed", c);
      toast(done ? "삭제를 저장했습니다. 다른 화면에는 1~2분 뒤 반영돼요." : "이미 저장소에서 삭제된 기사예요.");
    } catch (e) {
      toast("저장에 실패했습니다(" + e.message + "). 이 브라우저에서는 숨겨 둔 상태예요.");
    }
  }

  // ── GitHub 저장(삭제 기록) ────────────────────
  const ghHeaders = t => ({ Authorization: "Bearer " + t, Accept: "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28" });
  const b64dec = s => new TextDecoder().decode(Uint8Array.from(atob(s.replace(/\s/g, "")), c => c.charCodeAt(0)));
  const b64enc = s => {
    const b = new TextEncoder().encode(s); let bin = "";
    for (let i = 0; i < b.length; i += 0x8000) bin += String.fromCharCode(...b.subarray(i, i + 0x8000));
    return btoa(bin);
  };
  // 날짜 파일을 읽어 mutate(data)로 고친 뒤 커밋. 고칠 게 없으면 false. 동시에 다른 커밋이 있으면 다시 읽어 재시도
  async function ghEditDay(date, mutate, message, token) {
    const url = `https://api.github.com/repos/${GH.owner}/${GH.repo}/contents/docs/data/days/${date}.json`;
    for (let attempt = 0; attempt < 3; attempt++) {
      const r = await fetch(`${url}?ref=${GH.branch}`, { headers: ghHeaders(token), cache: "no-store" });
      if (r.status === 401 || r.status === 403) throw new Error("키가 맞지 않거나 권한이 없어요");
      if (!r.ok) throw new Error("파일을 읽지 못했어요 " + r.status);
      const meta = await r.json();
      const data = JSON.parse(b64dec(meta.content));
      if (!mutate(data)) return false;
      const put = await fetch(url, {
        method: "PUT", headers: { ...ghHeaders(token), "Content-Type": "application/json" },
        body: JSON.stringify({ message, content: b64enc(JSON.stringify(data, null, 1)), sha: meta.sha, branch: GH.branch }),
      });
      if (put.ok) return true;
      if (put.status !== 409 && put.status !== 422) throw new Error("저장하지 못했어요 " + put.status);
    }
    throw new Error("다른 저장과 겹쳤어요. 잠시 뒤 다시 시도해 주세요");
  }

  function setupToken() {
    const cur = store.get("ghToken", "");
    const v = prompt("삭제를 모든 화면에 저장하려면 GitHub 키를 붙여넣으세요.\n(fine-grained token · 이 저장소만 · Contents 읽기/쓰기)\n키는 이 브라우저에만 저장됩니다. 비우고 확인하면 등록이 해제됩니다." + (cur ? "\n\n※ 현재 등록되어 있어요." : ""), "");
    if (v === null) return;
    store.set("ghToken", v.trim());
    toast(v.trim() ? "저장 키를 등록했습니다. 이제 삭제가 모든 화면에 반영돼요." : "저장 키를 해제했습니다.");
  }
  function renderTrash(rows) {
    const box = document.createElement("section");
    box.className = "sec trash";
    box.innerHTML = `<header><h2>삭제한 기사</h2><span class="ko">삭제 저장 키가 없으면 이 브라우저에서만 숨겨져요 · 되살리면 목록에 다시 나타납니다</span><span class="count">${rows.length}건</span></header>`;
    if (!rows.length) { box.insertAdjacentHTML("beforeend", `<p class="empty">이 기간에 삭제한 기사가 없습니다.</p>`); return box; }
    const name = Object.fromEntries(SECTIONS.map(([k, , ko]) => [k, ko]));
    box.insertAdjacentHTML("beforeend", `<div class="trash-actions"><button class="btn" type="button" id="restoreAll">전체 되살리기</button></div>`);
    for (const it of rows) {
      const row = document.createElement("div");
      row.className = "trash-row";
      row.innerHTML = `<div><a href="${esc(it.url)}" target="_blank" rel="noopener">${esc(it.title)}</a>
        <div class="meta"><span>[${esc(it.press)}]</span><span>–</span><time>${esc(it.date_label)}</time><span class="chip">${esc(name[it.section] || "")}</span>${it._repo ? `<span class="chip">저장소에 기록됨</span>` : ""}</div></div>
        <button class="btn" type="button">되살리기</button>`;
      row.querySelector("button").addEventListener("click", () => restoreItems([it.url]));
      box.append(row);
    }
    box.querySelector("#restoreAll").addEventListener("click", () => restoreItems(rows.map(r => r.url)));
    return box;
  }
  function updateTrashBtn() {
    const b = $("#trashBtn"), n = state.view.removedRows.length;
    b.hidden = !n && !state.trash;
    b.textContent = state.trash ? "← 클리핑으로 돌아가기" : `삭제한 기사 ${n}건`;
  }

  function renderExcluded(rows) {
    const box = document.createElement("section");
    box.className = "sec";
    box.innerHTML = `<header><h2>제외된 기사</h2><span class="ko">AI가 걸러낸 기사와 사유 · 필터 점검용</span><span class="count">${rows.length}건</span></header>`;
    if (!rows.length) { box.insertAdjacentHTML("beforeend", `<p class="empty">제외 기록이 없습니다.</p>`); return box; }
    const name = Object.fromEntries(SECTIONS.map(([k, , ko]) => [k, ko]));
    box.insertAdjacentHTML("beforeend", `<div class="ex-table-wrap"><table class="ex-table">
      <thead><tr><th>단계</th><th>분류</th><th>기사</th><th>사유</th></tr></thead><tbody>
      ${rows.filter(matchQ2).map(r => `<tr><td class="mono">${esc(r.stage)}</td><td>${esc(name[r.section] || "")}</td>
        <td><a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.title)}</a>${r.press ? ` <span class="chip">${esc(r.press)}</span>` : ""}</td>
        <td>${esc(r.reason)}</td></tr>`).join("")}
      </tbody></table></div>`);
    return box;
  }
  const matchQ2 = r => !state.q || (r.title + " " + r.reason).toLowerCase().includes(state.q.toLowerCase());

  function renderRail() {
    const ul = $("#days");
    ul.innerHTML = "";
    for (const d of state.index.dates.slice(0, 30)) {
      const li = document.createElement("li");
      const n = state.cache[d] ? state.cache[d].items.filter(i => !state.removed[i.url]).length : "";
      const cur = state.mode === "day" ? d === state.day : (d >= state.from && d <= state.to);
      li.innerHTML = `<button type="button" ${cur ? 'aria-current="true"' : ""}><span>${d.slice(5).replace("-", ".")} (${shortDow(d)})</span><span class="n">${n}</span></button>`;
      li.firstElementChild.addEventListener("click", () => { setMode("day"); state.day = d; render(); });
      ul.append(li);
    }
    const counts = Object.fromEntries(SECTIONS.map(([k]) => [k, state.view.rest.filter(i => i.section === k).length]));
    $("#toc").innerHTML = SECTIONS.map(([k, , ko]) => `<li><a href="#sec-${k}">${esc(ko)}<span class="n">${counts[k]}</span></a></li>`).join("")
      + (state.view.series.length ? `<li><a href="#sec-series">시리즈 기획<span class="n">${state.view.series.length}</span></a></li>` : "");
    $("#toc").querySelectorAll("a").forEach(a => a.addEventListener("click", e => {
      e.preventDefault(); document.getElementById(a.getAttribute("href").slice(1))?.scrollIntoView({ behavior: "smooth", block: "start" });
    }));
  }

  function renderPeriod(dates) {
    const s = dates[dates.length - 1], e = dates[0];
    const n = state.view.items.length;
    const w = state.mode === "day" && state.cache[state.day] && state.cache[state.day].window;
    const span = w ? ` (${fmtW(w.from)} ~ ${fmtW(w.to)})` : "";
    $("#period").textContent = state.mode === "day"
      ? `${dotDate(state.day)} (${shortDow(state.day)}) 발행분 · ${n}건${span}`
      : `${dotDate(state.from)} ~ ${dotDate(state.to)} · ${dates.length}일 · ${n}건`;
  }

  function setMode(m) {
    state.mode = m;
    document.querySelectorAll("#mode button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.mode === m)));
    $("#rangeBox").hidden = m !== "range";
  }

  // ── 선택 & 복사 ──────────────────────────────
  function savePicked() {
    const keep = new Set(state.view ? state.view.items.map(i => i.url) : []);
    // 화면 밖 선택도 유지하되 너무 쌓이지 않게 최근 500건만
    store.set("picked", [...state.picked].slice(-500));
    return keep;
  }
  function pickedInView() {
    const v = state.view;
    return {
      rest: v.rest.filter(i => state.picked.has(i.url)),
      series: v.series.map(s => ({ ...s, items: s.items.filter(i => state.picked.has(i.url)) })).filter(s => s.items.length),
    };
  }
  function updateCopy() {
    const p = pickedInView();
    const n = p.rest.length + p.series.reduce((a, s) => a + s.items.length, 0);
    const b = $("#copyBtn");
    b.disabled = n === 0;
    b.textContent = n ? `선택 ${n}건 메일 형식으로 복사` : "기사를 체크하면 복사할 수 있어요";
    const w = $("#wordBtn");
    if (w) { w.disabled = n === 0; w.textContent = n ? `선택 ${n}건 워드로 내보내기` : "워드로 내보내기"; }
  }

  function buildMail() {
    const p = pickedInView();
    const dates = state.view.dates;
    const s = dates[dates.length - 1], e = dates[0];
    const F = "font-family:'맑은 고딕','Malgun Gothic',sans-serif;font-size:10pt;line-height:1.6;";
    let html = `<div style="${F}">`, text = "";
    if (state.withHeader) {
      html += `<p style="margin:0 0 4px"><b>Fandom &amp; Music IP Business Trend News – ${dotDate(e)}</b></p>
        <p style="margin:0 0 14px">- 모니터링 기간: ${dotDate(s)} ~ ${dotDate(e)}<br>- 모니터링 대상: 국내 매체 국/영문 기사, 해외 매체 영문 기사</p>`;
      text += `Fandom & Music IP Business Trend News – ${dotDate(e)}\n- 모니터링 기간: ${dotDate(s)} ~ ${dotDate(e)}\n- 모니터링 대상: 국내 매체 국/영문 기사, 해외 매체 영문 기사\n\n`;
    }
    for (const [key, en] of SECTIONS) {
      const list = sortItems(p.rest.filter(i => i.section === key));
      if (!list.length) continue;
      if (state.withHeader) {   // 머리말 해제 시 [섹션명]도 빼고 기사만 복사
        html += `<p style="margin:14px 0 8px"><b>[${esc(en)}]</b></p>`;
        text += `[${en}]\n`;
      }
      for (const it of list) {
        html += `<p style="margin:0 0 4px"><b><a href="${esc(it.url)}">${esc(it.title)}</a> [${esc(it.press)}] – ${esc(it.date_label)}</b></p>
          <p style="margin:0">${md(it.summary).replace(/\n/g, "<br>")}</p><p class="MsoNormal" style="margin:0"><o:p>&nbsp;</o:p></p>`;
        text += `${it.title} [${it.press}] – ${it.date_label}\n${it.url}\n${plain(it.summary)}\n\n`;
      }
    }
    if (p.series.length) {
      if (state.withHeader) {
        html += `<p style="margin:14px 0 8px"><b>[추가]</b></p>`;
        text += `[추가]\n`;
      }
      for (const s of p.series) {
        html += `<p style="margin:0 0 4px">${esc(s.press)} 시리즈 기획</p><p style="margin:0">` +
          s.items.map(i => `<a href="${esc(i.url)}">${esc(i.title)}</a>${s.mixed ? ` [${esc(i.press)}]` : ""}`).join("<br>") + `</p><p class="MsoNormal" style="margin:0"><o:p>&nbsp;</o:p></p>`;
        text += `${s.press} 시리즈 기획\n` + s.items.map(i => `${i.title}${s.mixed ? ` [${i.press}]` : ""} ${i.url}`).join("\n") + "\n\n";
      }
    }
    return { html: html + "</div>", text: text.trim() };
  }


  // 체크한 기사를 워드 파일(.doc)로 저장. 메일 복사와 같은 양식(머리말·섹션명 포함 여부도 같은 체크박스를 따름)
  function exportWord() {
    const { html } = buildMail();
    const dates = state.view.dates;
    const s = dates[dates.length - 1], e = dates[0];
    const name = "Fandom_Music_IP_Trend_News_" + (s === e ? e : s + "_" + e).replace(/-/g, "") + ".doc";
    const doc = `<html xmlns:o="urn:schemas-microsoft-com:office:office" xmlns:w="urn:schemas-microsoft-com:office:word" xmlns="http://www.w3.org/TR/REC-html40">
<head><meta charset="utf-8"><title>${esc(name)}</title>
<!--[if gte mso 9]><xml><w:WordDocument><w:View>Print</w:View><w:Zoom>100</w:Zoom></w:WordDocument></xml><![endif]-->
<style>@page{size:A4;margin:2.2cm 2cm}body{font-family:'맑은 고딕','Malgun Gothic',sans-serif;font-size:10pt;line-height:1.6}a{color:#0563c1}</style>
</head><body>${html}</body></html>`;
    const blob = new Blob(["\ufeff", doc], { type: "application/msword" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = name;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  }

  async function copyMail() {
    const { html, text } = buildMail();
    try {
      if (window.ClipboardItem && navigator.clipboard?.write) {
        await navigator.clipboard.write([new ClipboardItem({
          "text/html": new Blob([html], { type: "text/html" }),
          "text/plain": new Blob([text], { type: "text/plain" }),
        })]);
        return toast("복사했습니다. 메일 본문에 붙여넣으면 링크·굵게 표시가 유지됩니다.");
      }
      throw new Error("no rich clipboard");
    } catch {
      // 대체: 화면 밖에 서식 있는 영역을 만들어 선택 후 복사
      const box = document.createElement("div");
      box.contentEditable = "true"; box.innerHTML = html;
      Object.assign(box.style, { position: "fixed", left: "-9999px", top: "0" });
      document.body.append(box);
      const range = document.createRange(); range.selectNodeContents(box);
      const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
      let ok = false;
      try { ok = document.execCommand("copy"); } catch { ok = false; }
      sel.removeAllRanges(); box.remove();
      if (ok) return toast("복사했습니다. 메일 본문에 붙여넣으세요.");
      try { await navigator.clipboard.writeText(text); toast("서식 없이 텍스트로 복사했습니다."); }
      catch { toast("이 브라우저에서는 복사가 막혀 있습니다. 다른 브라우저에서 열어주세요."); }
    }
  }

  let toastTimer;
  function toast(msg, actionLabel, onAction) {
    const t = $("#toast");
    t.textContent = msg;
    if (actionLabel) {
      const b = document.createElement("button");
      b.type = "button"; b.className = "toast-act"; b.textContent = actionLabel;
      b.addEventListener("click", () => { t.hidden = true; clearTimeout(toastTimer); onAction(); });
      t.append(b);
    }
    t.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, actionLabel ? 6000 : 2600);
  }

  // ── 시작 ─────────────────────────────────────
  async function start() {
    try { state.index = await loadIndex(); }
    catch (e) { $("#main").innerHTML = `<p class="empty">${esc(e.message)}. 첫 수집이 끝난 뒤 다시 열어주세요.</p>`; return; }
    const ds = state.index.dates;
    if (!ds.length) { $("#main").innerHTML = `<p class="empty">아직 수집된 날짜가 없습니다.</p>`; return; }
    state.day = ds[0];
    state.to = ds[0];
    state.from = ds[Math.min(ds.length - 1, 6)];
    $("#from").min = $("#to").min = ds[ds.length - 1];
    $("#from").max = $("#to").max = ds[0];
    $("#from").value = state.from; $("#to").value = state.to;
    $("#updated").textContent = state.index.updated ? "업데이트 " + state.index.updated.replace("T", " ").slice(0, 16) : "";
    $("#withHeader").checked = state.withHeader;
    if (SAMPLE) $("#sampleNote").hidden = false;
    if (REVIEW) $("#tabs").hidden = false;
    // 최근 30일 건수 표시용 미리 읽기
    await Promise.all(ds.slice(0, 30).map(loadDay));

    $("#mode").addEventListener("click", e => {
      const m = e.target.closest("button")?.dataset.mode; if (!m) return;
      setMode(m); render();
    });
    $("#tabs").addEventListener("click", e => {
      const t = e.target.closest("button")?.dataset.tab; if (!t) return;
      state.tab = t;
      document.querySelectorAll("#tabs button").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.tab === t)));
      render();
    });
    for (const id of ["from", "to"]) $("#" + id).addEventListener("change", () => {
      let f = $("#from").value, t = $("#to").value;
      if (f && t && f > t) [f, t] = [t, f];
      state.from = f || state.from; state.to = t || state.to; render();
    });
    let qTimer;
    $("#q").addEventListener("input", e => { clearTimeout(qTimer); qTimer = setTimeout(() => { state.q = e.target.value.trim(); render(); }, 180); });
    $("#withHeader").addEventListener("change", e => { state.withHeader = e.target.checked; store.set("withHeader", state.withHeader); });
    $("#pickAll").addEventListener("click", () => { state.view.items.forEach(i => state.picked.add(i.url)); savePicked(); render(); });
    $("#pickNone").addEventListener("click", () => { state.view.items.forEach(i => state.picked.delete(i.url)); savePicked(); render(); });
    $("#copyBtn").addEventListener("click", copyMail);
    $("#wordBtn")?.addEventListener("click", exportWord);
    $("#trashBtn").addEventListener("click", () => { state.trash = !state.trash; render(); });
    $("#tokenBtn").addEventListener("click", setupToken);
    setMode("day");
    render();
  }
  start();
})();
