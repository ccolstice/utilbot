(() => {
  "use strict";
  const tg = window.Telegram?.WebApp;
  tg?.ready(); tg?.expand();
  const headers = { "X-Telegram-Init-Data": tg?.initData || "", "Content-Type": "application/json" };
  const $ = (id) => document.getElementById(id);
  const state = { business: [], groups: [], reactions: {}, agent: {}, accounts: [], selectedAccountId: 0, tasks: [], selectedTab: "business" };
  const modeNames = { bydlo: "Быдло", troll: "Тролль", office: "Офис", reshala: "Решала" };
  const modeDescriptions = {
    bydlo: "Резкий и нарочито грубый стиль.", troll: "Ироничный и провокационный стиль.",
    office: "Сухой деловой тон.", reshala: "Уверенный, решительный тон."
  };
  function esc(value) { return String(value ?? "").replace(/[&<>"']/g, c => ({ "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;" }[c])); }
  function toast(message) { const el = $("toast"); el.textContent = message; el.classList.add("visible"); clearTimeout(toast.timer); toast.timer = setTimeout(() => el.classList.remove("visible"), 2200); tg?.HapticFeedback?.notificationOccurred?.("success"); }
  function fail(message) { const el = $("notice"); el.textContent = message; el.hidden = false; el.scrollIntoView({ behavior:"smooth", block:"nearest" }); }
  async function api(path, body) {
    if (body && (path.startsWith("/api/secretary/groups/") || path === "/api/secretary/reactions")) {
      body = { ...body, account_id: state.selectedAccountId };
    }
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
    const activeAccount=state.accounts.find(a=>Number(a.telegram_user_id)===Number(state.selectedAccountId));
    $("profile-context").textContent=`Профиль: ${activeAccount?.primary?"⭐ Основной · ":""}${activeAccount?.name||activeAccount?.username||state.selectedAccountId}. Все изменения ниже относятся только к нему.`;
    const ready = state.agent.enabled;
    $("agent-status").innerHTML = ready
      ? `<span class="status-icon">✦</span><span><strong>${state.agent.emergency_stop ? "Агент остановлен" : state.agent.analysis_enabled ? "Агент готов" : "Агент на связи"}</strong><br>${state.agent.emergency_stop ? "Сработала аварийная остановка." : state.agent.archive_configured ? "Архив подключён." : "Архив не подключён — режимы сохранения и автопамять недоступны."} ${state.agent.analysis_enabled ? "Анализ включён в конфигурации." : "Автоанализ отключён в настройках Render."}</span>`
      : '<span class="status-icon">◌</span><span><strong>Агент пока выключен</strong><br>Проверь TELETHON_READONLY_POC_ENABLED и секретарь-агента в переменных Render.</span>';
    const list = $("group-list");
    if (!state.groups.length) { list.innerHTML = '<div class="empty-card">Выбери группу кнопкой выше. После этого здесь появятся её функции.</div>'; }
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
      ${reactionRow("owner", "Мои сообщения", ownerEmojis, (prefs.owner_emojis||[]).length, prefs.owner_enabled, prefs.owner_every || 1, locked)}
      ${reactionRow("target", `Сообщения выбранного человека · ${targetLabel}`, targetEmojis, (prefs.target_emojis||[]).length, prefs.target_enabled, prefs.target_every || 1, locked, !prefs.target_user_id)}
      <div class="reaction-person-action"><button class="small-action" data-pick-user="1" type="button" ${ready ? "" : "disabled"}>Выбрать человека</button></div>
      ${locked ? '<p class="section-description">Реакции недоступны: проверь настройки агента и флаг AGENT_ALLOW_REACTIONS в Render.</p>' : ""}`;
  }
  function reactionRow(feature, title, emojis, emojiCount, enabled, every, locked, needsTarget=false) {
    return `<div class="reaction-setting"><div class="toggle-row"><span class="toggle-info"><strong>${esc(title)}</strong><small class="emoji-summary">${esc(emojis || "стандартный набор")} · ${emojiCount} шт.</small></span><button class="small-action" data-emojis="${feature}" type="button">Эмодзи</button><button class="switch ${enabled ? "on" : ""}" data-reaction="${feature}" aria-label="Включить реакции" ${locked&&!enabled || needsTarget&&!enabled ? "disabled" : ""}></button></div><label class="frequency-row">Частота <select class="select-control frequency-select" data-frequency="${feature}" aria-label="Частота реакций"><option value="1" ${every===1?"selected":""}>На каждое сообщение</option><option value="2" ${every===2?"selected":""}>Каждое 2-е</option><option value="3" ${every===3?"selected":""}>Каждое 3-е</option><option value="5" ${every===5?"selected":""}>Каждое 5-е</option><option value="10" ${every===10?"selected":""}>Каждое 10-е</option><option value="20" ${every===20?"selected":""}>Каждое 20-е</option></select></label><small class="frequency-help">Счёт сообщений отдельный в каждой группе.</small></div>`;
  }
  function renderAccounts() {
    $("accounts-count").textContent = `${state.accounts.filter(a=>a.enabled).length}/${state.accounts.length}`;
    const locationLabel = state.agent?.account_commands_here ? "в Secretary" : "в Утилботе";
    $("account-location").textContent = locationLabel;
    if (!state.accounts.length) { $("account-list").innerHTML = '<div class="empty-card">Подключи основной аккаунт командой /telethonpoc ' + locationLabel + '.</div>'; return; }
    $("account-list").innerHTML = state.accounts.map(a=>{
      const id=Number(a.telegram_user_id), active=id===Number(state.selectedAccountId);
      const label=a.primary?`⭐ Основной · ${a.name}`:`@${a.username||a.name} · ${id}`;
      const disabled=!a.enabled;
      return `<button type="button" class="chat-card account-profile-card ${active?"profile-active":""}" data-account-select="${id}" ${disabled?"disabled":""}><span class="avatar ${active?"green":""}">${esc(initials(a.name||label))}</span><span class="card-copy"><strong>${esc(label)}</strong><small>${disabled?"Выключен · включи через /telethonaccounts":active?"Сейчас настраивается этот профиль":"Отдельные группы и параметры"}</small></span><span class="card-trailing"><span class="mode-pill ${active?"":"off"}">${disabled?"Выключен":active?"Выбран":"Выбрать"}</span><span class="chevron">${disabled?"⏸":"›"}</span></span></button>`;
    }).join("");
  }
  function renderGlobalControls() {
    const a=state.agent;
    $("global-controls").innerHTML = `${controlToggle("emergency_stop",a.emergency_stop,"Аварийная остановка","Останавливает фоновые действия и реакции.","⛔",false)}${controlToggle("summaries",a.summaries_enabled,"Сводки за день","Отправлять в архив дневную сводку по темам DIGEST.","▦",!a.archive_configured)}${controlToggle("request_budget",a.request_budget_enabled,"Лимит запросов","Ограничивает число обращений агента к AI за сутки.","⏱",false)}`;
  }
  function controlToggle(feature,enabled,title,description,icon,disabled) { return `<div class="feature-row"><span class="feature-icon">${icon}</span><span class="toggle-info"><strong>${esc(title)}</strong><small>${esc(description)}</small></span><button class="switch ${enabled?"on":""}" data-agent-control="${feature}" aria-label="${esc(title)}" ${disabled?"disabled":""}></button></div>`; }
  function renderTaskScope() { const select=$("task-scope"), current=select.value||"all";select.innerHTML='<option value="all">Все выбранные группы</option>'+state.groups.map(g=>`<option value="${g.chat_id}">${esc(g.title)}</option>`).join("");if([...select.options].some(o=>o.value===current))select.value=current; }
  function renderTasks() {
    const names={queued:"В очереди",processing:"Выполняется",completed:"Готово",failed:"Ошибка",cancelled:"Отменена"};
    $("tasks-count").textContent=state.tasks.length;
    if(!state.tasks.length){$("task-list").innerHTML='<div class="empty-card">Задач пока нет. Выбери готовый вопрос или напиши свой выше.</div>';return;}
    $("task-list").innerHTML=state.tasks.map((t,i)=>{const q=t.metadata?.question|| (t.task_type==="archive_backfill"?"Загрузка истории":"Задача агента");const actions=[];if(["queued","processing"].includes(t.status))actions.push(`<button class="small-action" data-task-action="cancel" data-task-id="${esc(t.id)}" type="button">Отменить</button>`);if(t.status==="failed")actions.push(`<button class="small-action" data-task-action="retry" data-task-id="${esc(t.id)}" type="button">Повторить</button>`);return `<article class="task-card" style="animation-delay:${Math.min(i,8)*.025}s"><div class="task-top"><strong>${esc(names[t.status]||t.status)}</strong><small>${t.scope_peer_id?esc(state.groups.find(g=>g.chat_id===Number(t.scope_peer_id))?.title||"Выбранная группа"):"Все выбранные группы"}</small></div><p>${esc(q)}</p>${t.last_error?`<small class="task-error">${esc(t.last_error)}</small>`:""}<div class="task-actions">${actions.join("")}</div></article>`;}).join("");
  }
  async function loadTasks() { $("task-list").innerHTML='<div class="loading-card">Загружаю задачи…</div>';try{const data=await api("/api/secretary/tasks");state.tasks=data.tasks||[];state.tasksLoaded=true;renderTasks();}catch(error){$("task-list").innerHTML=`<div class="empty-card">${esc(error.message)}</div>`;} }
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
      </div><button class="small-action remove-group-button" data-remove-group="${group.chat_id}" type="button">Убрать группу из агента</button>`;
    dialog.dataset.groupIndex=String(index); dialog.dataset.businessIndex=""; dialog.showModal();
  }
  async function showGroupCandidates() {
    const dialog=$("chat-dialog"), content=$("dialog-content");
    content.innerHTML='<div class="loading-card">Загружаю недавние Telegram-группы…</div>';
    dialog.dataset.groupIndex=""; dialog.dataset.businessIndex=""; dialog.showModal();
    try {
      const {groups=[]}=await api(`/api/secretary/group-candidates?account_id=${state.selectedAccountId}`);
      const available=groups.filter(g=>!g.selected);
      content.innerHTML=`<div class="sheet-title"><span class="avatar green">＋</span><h2>Добавить группу</h2><p>Показываю группы выбранного Telegram-аккаунта. Новая группа добавится только в его профиль.</p></div><div class="setting-group">${available.length?available.map(g=>`<button class="mode-choice" data-candidate-group="${g.chat_id}" data-candidate-title="${esc(g.title)}" type="button"><span><strong>${esc(g.title)}</strong><small>Добавить в профиль</small></span><span class="choice-check">＋</span></button>`).join(""):'<div class="empty-card">Новых групп не нашлось. Убедись, что выбранный аккаунт состоит в нужной группе, затем обнови список.</div>'}</div>`;
    } catch(error) { content.innerHTML=`<div class="empty-card">${esc(error.message)}</div>`; }
  }
  async function refresh() {
    $("notice").hidden=true;
    try { const remembered=Number(localStorage.getItem("secretary-profile-account")||0); let data; try { data=await api(remembered?`/api/secretary/state?account_id=${remembered}`:"/api/secretary/state"); } catch(error) { localStorage.removeItem("secretary-profile-account"); data=await api("/api/secretary/state"); } state.business=data.business_chats||[]; state.groups=data.groups||[]; state.reactions=data.reactions||{}; state.agent=data.agent||{}; state.accounts=data.accounts||[]; state.selectedAccountId=Number(data.selected_account_id||0); if(state.selectedAccountId)localStorage.setItem("secretary-profile-account",String(state.selectedAccountId)); renderBusiness(); renderGroups(); renderAccounts(); renderGlobalControls(); renderTaskScope();if(state.selectedTab==="tasks")await loadTasks(); }
    catch(error) { fail(error.message.includes("Открой Mini App") ? "Открой эту страницу из Telegram-бота секретаря: авторизация Mini App работает только внутри Telegram." : error.message); $("business-list").innerHTML='<div class="empty-card">Не получилось загрузить настройки.</div>'; }
  }
  async function withUpdate(button, action) { if(button) button.disabled=true; try { await action(); await refresh(); toast("Сохранено"); } catch(error) { fail(error.message); } finally { if(button) button.disabled=false; } }
  document.querySelectorAll(".tab").forEach(button=>button.addEventListener("click",()=>{state.selectedTab=button.dataset.tab;document.querySelectorAll(".tab").forEach(x=>x.classList.toggle("active",x===button));document.querySelectorAll(".panel").forEach(x=>x.classList.toggle("active",x.id===`${state.selectedTab}-panel`));if(state.selectedTab==="tasks")loadTasks();tg?.HapticFeedback?.selectionChanged?.();}));
  $("refresh").addEventListener("click",refresh);
  $("business-list").addEventListener("click",event=>{const card=event.target.closest("[data-business]");if(card)openBusiness(Number(card.dataset.business));});
  $("group-list").addEventListener("click",event=>{const card=event.target.closest("[data-group]");if(card)openGroup(Number(card.dataset.group));});
  $("add-group").addEventListener("click",showGroupCandidates);
  $("chat-dialog").addEventListener("click",event=>{if(event.target===event.currentTarget)event.currentTarget.close();const dialog=event.currentTarget;const mode=event.target.closest("[data-mode]");if(mode){const index=Number(dialog.dataset.businessIndex),chat=state.business[index];withUpdate(mode,async()=>{await api(`/api/secretary/business/${chat.chat_id}`,{connection_id:chat.connection_id,mode:mode.dataset.mode==="off"?null:mode.dataset.mode});dialog.close();});}
    const candidate=event.target.closest("[data-candidate-group]");if(candidate){const id=Number(candidate.dataset.candidateGroup),title=candidate.dataset.candidateTitle;withUpdate(candidate,async()=>{await api(`/api/secretary/groups/${id}`,{action:"selected",value:true});dialog.close();});return;}
    const remove=event.target.closest("[data-remove-group]");if(remove){if(!window.confirm("Убрать группу из агента? Мониторинг и её настройки агента выключатся."))return;const id=Number(remove.dataset.removeGroup);withUpdate(remove,async()=>{await api(`/api/secretary/groups/${id}`,{action:"selected",value:false});dialog.close();});return;}
    const control=event.target.closest("[data-feature]");if(control&&control.dataset.feature!=="archive_mode"){const group=state.groups[Number(event.currentTarget.dataset.groupIndex)],key=control.dataset.feature;withUpdate(control,()=>api(`/api/secretary/groups/${group.chat_id}`,{action:key,value:!group[`${key==="monitor"?"monitor_enabled":key==="analysis"?"auto_analysis":"auto_memory"}`]}));}
  });
  $("chat-dialog").addEventListener("change",event=>{const control=event.target.closest('[data-feature="archive_mode"]');if(!control)return;const group=state.groups[Number(event.currentTarget.dataset.groupIndex)];withUpdate(control,()=>api(`/api/secretary/groups/${group.chat_id}`,{action:"archive_mode",value:control.value}));});
  $("reaction-controls").addEventListener("click",async event=>{
    const toggle=event.target.closest("[data-reaction]");if(toggle){const feature=toggle.dataset.reaction;withUpdate(toggle,()=>api("/api/secretary/reactions",{feature,enabled:!state.reactions[`${feature}_enabled`]}));return;}
    const emojis=event.target.closest("[data-emojis]");if(emojis){const feature=emojis.dataset.emojis;const current=(state.reactions[`${feature}_emojis`]||[]).join("\n");$("dialog-content").innerHTML=`<div class="sheet-title"><span class="avatar">✦</span><h2>Выбери реакции</h2><p>Вставь до 20 эмодзи — каждое с новой строки или просто подряд. Бот случайно выбирает из всего списка.</p></div><div class="setting-group"><textarea id="emoji-input" class="emoji-input" rows="5" maxlength="160" placeholder="✨\n💜\n🫶">${esc(current)}</textarea><button class="mode-choice selected" data-dialog-action="save-emojis" type="button"><strong>Сохранить набор</strong><span class="choice-check">✓</span></button></div>`;$("chat-dialog").dataset.businessIndex="";$("chat-dialog").dataset.groupIndex="";$("chat-dialog").dataset.reactionFeature=feature;$("chat-dialog").showModal();return;}
    const pick=event.target.closest("[data-pick-user]");if(pick){try{pick.disabled=true;const {users}=await api(`/api/secretary/reaction-candidates?account_id=${state.selectedAccountId}`);if(!users.length){toast("Пока нет недавних участников для выбора");return;}$("dialog-content").innerHTML=`<div class="sheet-title"><span class="avatar green">♡</span><h2>Кому ставить реакции?</h2><p>Показываю людей, которые недавно писали в группах агента.</p></div><div class="setting-group"><select id="target-user" class="select-control">${users.map(u=>`<option value="${u.user_id}" data-name="${esc(u.display_name)}">${esc(u.display_name)}</option>`).join("")}</select><button class="mode-choice selected" data-dialog-action="save-target" type="button"><strong>Выбрать человека</strong><span class="choice-check">✓</span></button></div>`;$("chat-dialog").dataset.businessIndex="";$("chat-dialog").dataset.groupIndex="";$("chat-dialog").showModal();}catch(error){fail(error.message);}finally{pick.disabled=false;}}
  });
  $("reaction-controls").addEventListener("change",event=>{const select=event.target.closest("[data-frequency]");if(!select)return;const feature=select.dataset.frequency;withUpdate(select,()=>api("/api/secretary/reactions",{feature,every:Number(select.value)}));});
  $("account-list").addEventListener("click",event=>{const button=event.target.closest("[data-account-select]");if(!button)return;const id=Number(button.dataset.accountSelect);withUpdate(button,async()=>{await api("/api/secretary/accounts/select",{telegram_user_id:id});state.selectedAccountId=id;localStorage.setItem("secretary-profile-account",String(id));});});
  $("global-controls").addEventListener("click",event=>{const toggle=event.target.closest("[data-agent-control]");if(!toggle)return;const feature=toggle.dataset.agentControl;const key=feature==="emergency_stop"?"emergency_stop":feature==="summaries"?"summaries_enabled":"request_budget_enabled";withUpdate(toggle,()=>api("/api/secretary/agent-control",{feature,enabled:!state.agent[key]}));});
  $("task-form").addEventListener("submit",async event=>{event.preventDefault();const button=event.currentTarget.querySelector('[type="submit"]'),question=$("task-question").value.trim();if(!question){fail("Напиши вопрос или выбери готовый вариант.");return;}await withUpdate(button,async()=>{await api("/api/secretary/tasks",{question,scope_peer_id:$("task-scope").value});$("task-question").value="";});});
  $("task-form").addEventListener("click",event=>{const prompt=event.target.closest("[data-prompt]");if(prompt){$("task-question").value=prompt.dataset.prompt;$("task-question").focus();}});
  $("task-list").addEventListener("click",event=>{const action=event.target.closest("[data-task-action]");if(!action)return;withUpdate(action,()=>api(`/api/secretary/tasks/${encodeURIComponent(action.dataset.taskId)}/${action.dataset.taskAction}`,{}));});
  $("refresh-tasks").addEventListener("click",loadTasks);
  $("chat-dialog").addEventListener("click",event=>{const action=event.target.closest("[data-dialog-action]");if(!action)return;const dialog=event.currentTarget;if(action.dataset.dialogAction==="save-emojis"){const feature=dialog.dataset.reactionFeature;withUpdate(action,async()=>{await api("/api/secretary/reactions",{feature,emojis:$("emoji-input").value});dialog.close();});}else if(action.dataset.dialogAction==="save-target"){const select=$("target-user"),option=select.selectedOptions[0];withUpdate(action,async()=>{await api("/api/secretary/reactions",{feature:"target_user",user_id:Number(select.value),display_name:option.dataset.name});dialog.close();});}});
  refresh();
})();
