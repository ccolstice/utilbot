(() => {
  "use strict";
  const tg = window.Telegram?.WebApp;
  tg?.ready(); tg?.expand();
  const headers = { "X-Telegram-Init-Data": tg?.initData || "", "Content-Type": "application/json" };
  const $ = (id) => document.getElementById(id);
  const state = { business: [], groups: [], reactions: {}, agent: {}, selectedTab: "business" };
  const modeNames = { bydlo: "Быдло", troll: "Тролль", office: "Офис", reshala: "Решала" };
  const modeDescriptions = {
    bydlo: "Резкий и нарочито грубый стиль.", troll: "Ироничный и провокационный стиль.",
    office: "Сухой деловой тон.", reshala: "Уверенный, решительный тон."
  };
  function esc(value) { return String(value ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c])); }
  function toast(message) { const el = $("toast"); el.textContent = message; el.classList.add("visible"); clearTimeout(toast.timer); toast.timer = setTimeout(() => el.classList.remove("visible"), 2200); tg?.HapticFeedback?.notificationOccurred?.("success"); }
  function fail(message) { const el = $("notice"); el.textContent = message; el.hidden = false; el.scrollIntoView({ behavior:"smooth", block:"nearest" }); }
  async function api(path, body) {
    const response = await fetch(path, { method: body ? "POST" : "GET", headers, body: body ? JSON.stringify(body) : undefined });
    if (!response.ok) { const message = (await response.text()).slice(0, 360); throw new Error(message || "Не удалось выполнить действие."); }
    return response.json();
  }
  function initials(title) { return (String(title).trim().match(/[\p{L}\p{N}]/u)?.[0] || "✦").toUpperCase(); }
  function modeLabel(mode) { return modeNames[mode] || "Выключен"; }
  function renderBusiness() {
    $("business-count").textContent = state.business.length;
    const list = $("business-list");
    if (!state.business.length) { list.innerHTML = '<div class="empty-card">Пока нет личных Business-диалогов. Включи бота-секретаря в настройках Telegram Business и напиши человеку через этот профиль — чат появится здесь.</div>'; return; }
    list.innerHTML = state.business.map((chat, i) => {
      const active = Boolean(chat.mode), title = chat.title || `Чат ${chat.chat_id}`;
      return `<button type="button" class="chat-card" data-business="${i}" style="animation-delay:${Math.min(i,8)*.025}s"><span class="avatar">${esc(initials(title))}</span><span class="card-copy"><strong>${esc(title)}</strong><small>${chat.username ? "@" + esc(chat.username) : "Business-диалог"}</small></span><span class="card-trailing"><span class="mode-pill ${active ? "" : "off"}">${active ? '<i class="status-dot"></i>' : "·"} ${esc(modeLabel(chat.mode))}</span><span class="chevron">›</span></span></button>`;
    }).join("");
  }
  function renderGroups() {
    $("groups-count").textContent = state.groups.length;
    const ready = state.agent.enabled;
    $("agent-status").innerHTML = ready
      ? `<span class="status-icon">✦</span><span><strong>${state.agent.emergency_stop ? "Агент остановлен" : state.agent.analysis_enabled ? "Агент готов" : "Агент на связи"}</strong><br>${state.agent.emergency_stop ? "Сработала аварийная остановка." : state.agent.archive_configured ? "Архив подключён." : "Архив не подключён — режимы сохранения и автопамять недоступны."} ${state.agent.analysis_enabled ? "Анализ включён в конфигурации." : "Автоанализ отключён в настройках Render."}</span>`
      : '<span class="status-icon">◌</span><span><strong>Агент пока выключен</strong><br>Проверь TELETHON_READONLY_POC_ENABLED и секретарь-агента в переменных Render.</span>';
    const list = $("group-list");
    if (!state.groups.length) { list.innerHTML = '<div class="empty-card">Выбранных групп пока нет. Добавь группу через Telegram-бота секретаря в разделе «Группы», затем она появится здесь.</div>'; }
    else list.innerHTML = state.groups.map((group, i) => {
      const active = group.monitor_enabled;
      const features = [group.archive_mode !== "none" ? "Архив" : "", group.auto_analysis ? "Анализ" : "", group.auto_memory ? "Автопамять" : ""].filter(Boolean);
      return `<button type="button" class="group-card" data-group="${i}" style="animation-delay:${Math.min(i,8)*.025}s"><span class="avatar green">${esc(initials(group.title))}</span><span class="card-copy"><strong>${esc(group.title)}</strong><span class="feature-summary">${features.length ? features.map(x=>`<i class="tiny-chip on">${esc(x)}</i>`).join("") : '<i class="tiny-chip">Без дополнительных функций</i>'}</span></span><span class="card-trailing"><span class="mode-pill ${active ? "" : "off"}">${active ? '<i class="status-dot"></i> Наблюдает' : "Выключен"}</span><span class="chevron">›</span></span></button>`;
    }).join("");
    renderReactions(ready);
  }
  function renderReactions(ready) {
    const prefs = state.reactions, locked = !ready || !state.agent.analysis_enabled || state.agent.emergency_stop || !state.agent.reactions_allowed;
    const ownerEmojis = (prefs.owner_emojis || []).join(" "), targetEmojis = (prefs.target_emojis || []).join(" ");
    const targetLabel = prefs.target_name || (prefs.target_user_id ? `ID ${prefs.target_user_id}` : "человек не выбран");
    $("reaction-controls").innerHTML = `
      <div class="toggle-row"><span class="toggle-info"><strong>Мои сообщения</strong><small>Случайные реакции: ${esc(ownerEmojis || "по умолчанию")}</small></span><button class="small-action" data-emojis="owner" type="button">Эмодзи</button><button class="switch ${prefs.owner_enabled ? "on" : ""}" data-reaction="owner" aria-label="Включить реакции на мои сообщения" ${locked&&!prefs.owner_enabled ? "disabled" : ""}></button></div>
      <div class="toggle-row"><span class="toggle-info"><strong>Сообщения выбранного человека</strong><small>${esc(targetLabel)} · ${esc(targetEmojis || "набор по умолчанию")}</small></span><button class="small-action" data-pick-user="1" type="button" ${ready ? "" : "disabled"}>Выбрать</button><button class="small-action" data-emojis="target" type="button">Эмодзи</button><button class="switch ${prefs.target_enabled ? "on" : ""}" data-reaction="target" aria-label="Включить реакции выбранному человеку" ${locked&&!prefs.target_enabled || !prefs.target_user_id&&!prefs.target_enabled ? "disabled" : ""}></button></div>
      ${locked ? '<p class="section-description">Реакции недоступны: проверь настройки агента и флаг AGENT_ALLOW_REACTIONS в Render.</p>' : ""}`;
  }
  function openBusiness(index) {
    const chat = state.business[index], dialog = $("chat-dialog"), active = chat.mode;
    const choices = [{id:null,title:"Выключен",desc:"Секретарь не отвечает автоматически."}, ...Object.keys(modeDescriptions).map(id=>({id,title:modeNames[id],desc:modeDescriptions[id]}))];
    $("dialog-content").innerHTML = `<div class="sheet-title"><span class="avatar">${esc(initials(chat.title))}</span><h2>${esc(chat.title)}</h2><p>Выбери поведение секретаря для этого Business-диалога.</p></div><div class="setting-group"><h3>Режим ответа</h3><p>При включённом режиме секретарь автоматически отвечает входящим сообщениям в этом чате.</p>${choices.map(item=>`<button class="mode-choice ${active===item.id?"selected":""}" data-mode="${item.id ?? "off"}" type="button"><span><strong>${esc(item.title)}</strong><small>${esc(item.desc)}</small></span><span class="choice-check">${active===item.id?"✓":""}</span></button>`).join("")}</div>`;
    dialog.dataset.businessIndex = String(index); dialog.dataset.groupIndex = ""; dialog.showModal();
  }
  function toggleMarkup(key, title, description, enabled, icon, disabled=false) {
    return `<div class="feature-row"><span class="feature-icon">${icon}</span><span class="toggle-info"><strong>${esc(title)}</strong><small>${esc(description)}</small></span><button class="switch ${enabled?"on":""}" data-feature="${key}" aria-label="${esc(title)}" ${disabled?"disabled":""}></button></div>`;
  }
  function openGroup(index) {
    const group = state.groups[index], dialog=$("chat-dialog");
    const archiveDisabled = !state.agent.archive_configured;
    const dependentsDisabled = !group.monitor_enabled;
    $("dialog-content").innerHTML = `<div class="sheet-title"><span class="avatar green">${esc(initials(group.title))}</span><h2>${esc(group.title)}</h2><p>Включай только то, что нужно именно этой группе.</p></div>
      <div class="setting-group"><h3>Наблюдение</h3><p>Агент получает новые сообщения из этой группы. Остальные функции работают только при включённом наблюдении.</p>${toggleMarkup("monitor","Мониторинг сообщений","Базовое наблюдение за новой перепиской.",group.monitor_enabled,"◉",!state.agent.enabled&&!group.monitor_enabled)}</div>
      <div class="setting-group"><h3>Дополнительные функции</h3><p>${dependentsDisabled?"Сначала включи мониторинг группы. ":""}Архив сохраняет по выбранному режиму. Автоанализ может расходовать лимит ИИ.</p>
        <div class="feature-row"><span class="feature-icon">▤</span><span class="toggle-info"><strong>Сохранение в архив</strong><small>${group.archive_mode==="all"?"Все сообщения":group.archive_mode==="important"?"Только важное":"Выключено"}${archiveDisabled&&group.archive_mode==="none"?" · сначала подключи архив":""}</small></span><select class="select-control" data-feature="archive_mode"><option value="none" ${group.archive_mode==="none"?"selected":""}>Выключено</option><option value="important" ${group.archive_mode==="important"?"selected":""} ${archiveDisabled||dependentsDisabled?"disabled":""}>Только важное</option><option value="all" ${group.archive_mode==="all"?"selected":""} ${archiveDisabled||dependentsDisabled?"disabled":""}>Всё</option></select></div>
        ${toggleMarkup("analysis","Автоанализ","Разбирает сообщения, чтобы выделять важное.",group.auto_analysis,"✧",(!state.agent.analysis_enabled||dependentsDisabled)&&!group.auto_analysis)}
        ${toggleMarkup("memory","Автопамять","Сохраняет найденные факты в подключённый архив.",group.auto_memory,"▣",(archiveDisabled||dependentsDisabled)&&!group.auto_memory)}
      </div>`;
    dialog.dataset.groupIndex=String(index); dialog.dataset.businessIndex=""; dialog.showModal();
  }
  async function refresh() {
    $("notice").hidden=true;
    try { const data=await api("/api/secretary/state"); state.business=data.business_chats||[]; state.groups=data.groups||[]; state.reactions=data.reactions||{}; state.agent=data.agent||{}; renderBusiness(); renderGroups(); }
    catch(error) { fail(error.message.includes("Открой Mini App") ? "Открой эту страницу из Telegram-бота секретаря: авторизация Mini App работает только внутри Telegram." : error.message); $("business-list").innerHTML='<div class="empty-card">Не получилось загрузить настройки.</div>'; }
  }
  async function withUpdate(button, action) { if(button) button.disabled=true; try { await action(); await refresh(); toast("Сохранено"); } catch(error) { fail(error.message); } finally { if(button) button.disabled=false; } }
  document.querySelectorAll(".tab").forEach(button=>button.addEventListener("click",()=>{state.selectedTab=button.dataset.tab;document.querySelectorAll(".tab").forEach(x=>x.classList.toggle("active",x===button));document.querySelectorAll(".panel").forEach(x=>x.classList.toggle("active",x.id===`${state.selectedTab}-panel`));tg?.HapticFeedback?.selectionChanged?.();}));
  $("refresh").addEventListener("click",refresh);
  $("business-list").addEventListener("click",event=>{const card=event.target.closest("[data-business]");if(card)openBusiness(Number(card.dataset.business));});
  $("group-list").addEventListener("click",event=>{const card=event.target.closest("[data-group]");if(card)openGroup(Number(card.dataset.group));});
  $("chat-dialog").addEventListener("click",event=>{if(event.target===event.currentTarget)event.currentTarget.close();const dialog=event.currentTarget;const mode=event.target.closest("[data-mode]");if(mode){const index=Number(dialog.dataset.businessIndex),chat=state.business[index];withUpdate(mode,async()=>{await api(`/api/secretary/business/${chat.chat_id}`,{connection_id:chat.connection_id,mode:mode.dataset.mode==="off"?null:mode.dataset.mode});dialog.close();});}
    const control=event.target.closest("[data-feature]");if(control&&control.dataset.feature!=="archive_mode"){const group=state.groups[Number(event.currentTarget.dataset.groupIndex)],key=control.dataset.feature;withUpdate(control,()=>api(`/api/secretary/groups/${group.chat_id}`,{action:key,value:!group[`${key==="monitor"?"monitor_enabled":key==="analysis"?"auto_analysis":"auto_memory"}`]}));}
  });
  $("chat-dialog").addEventListener("change",event=>{const control=event.target.closest('[data-feature="archive_mode"]');if(!control)return;const group=state.groups[Number(event.currentTarget.dataset.groupIndex)];withUpdate(control,()=>api(`/api/secretary/groups/${group.chat_id}`,{action:"archive_mode",value:control.value}));});
  $("reaction-controls").addEventListener("click",async event=>{
    const toggle=event.target.closest("[data-reaction]");if(toggle){const feature=toggle.dataset.reaction;withUpdate(toggle,()=>api("/api/secretary/reactions",{feature,enabled:!state.reactions[`${feature}_enabled`]}));return;}
    const emojis=event.target.closest("[data-emojis]");if(emojis){const feature=emojis.dataset.emojis;const current=(state.reactions[`${feature}_emojis`]||[]).join("\n");$("dialog-content").innerHTML=`<div class="sheet-title"><span class="avatar">✦</span><h2>Выбери реакции</h2><p>Введи эмодзи списком: по одному или несколько в строке. Бот будет выбирать случайный.</p></div><div class="setting-group"><textarea id="emoji-input" class="emoji-input" rows="4" maxlength="160" placeholder="✨\n💜\n🫶">${esc(current)}</textarea><button class="mode-choice selected" data-dialog-action="save-emojis" type="button"><strong>Сохранить набор</strong><span class="choice-check">✓</span></button></div>`;$("chat-dialog").dataset.businessIndex="";$("chat-dialog").dataset.groupIndex="";$("chat-dialog").dataset.reactionFeature=feature;$("chat-dialog").showModal();return;}
    const pick=event.target.closest("[data-pick-user]");if(pick){try{pick.disabled=true;const {users}=await api("/api/secretary/reaction-candidates");if(!users.length){toast("Пока нет недавних участников для выбора");return;}$("dialog-content").innerHTML=`<div class="sheet-title"><span class="avatar green">♡</span><h2>Кому ставить реакции?</h2><p>Показываю людей, которые недавно писали в группах агента.</p></div><div class="setting-group"><select id="target-user" class="select-control">${users.map(u=>`<option value="${u.user_id}" data-name="${esc(u.display_name)}">${esc(u.display_name)}</option>`).join("")}</select><button class="mode-choice selected" data-dialog-action="save-target" type="button"><strong>Выбрать человека</strong><span class="choice-check">✓</span></button></div>`;$("chat-dialog").dataset.businessIndex="";$("chat-dialog").dataset.groupIndex="";$("chat-dialog").showModal();}catch(error){fail(error.message);}finally{pick.disabled=false;}}
  });
  $("chat-dialog").addEventListener("click",event=>{const action=event.target.closest("[data-dialog-action]");if(!action)return;const dialog=event.currentTarget;if(action.dataset.dialogAction==="save-emojis"){const feature=dialog.dataset.reactionFeature;withUpdate(action,async()=>{await api("/api/secretary/reactions",{feature,emojis:$("emoji-input").value});dialog.close();});}else if(action.dataset.dialogAction==="save-target"){const select=$("target-user"),option=select.selectedOptions[0];withUpdate(action,async()=>{await api("/api/secretary/reactions",{feature:"target_user",user_id:Number(select.value),display_name:option.dataset.name});dialog.close();});}});
  refresh();
})();
