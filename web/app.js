/* Pocket CalDAV web calendar.
 *
 * The calendar grid is FullCalendar (MIT, https://fullcalendar.io). Data comes
 * from the Pocket CalDAV management API: after signing in, the browser's
 * session cookie may use the /api/calendars/<own user>/... routes. Every
 * request that changes something sends the X-Pocket-Web header, which other
 * sites cannot add, so they cannot act with the user's cookie.
 */
'use strict';

const BROWSER_TZ = (Intl.DateTimeFormat().resolvedOptions().timeZone) || 'UTC';
const LANG = (navigator.language || 'en').toLowerCase().startsWith('zh') ? 'zh' : 'en';
const PALETTE = ['#1f6feb', '#e5533d', '#2da44e', '#bf8700', '#8250df', '#d6336c', '#0b8a8a', '#6e7781'];
const SIMPLE_FREQS = ['DAILY', 'WEEKLY', 'MONTHLY', 'YEARLY'];
const UTC_ZONES = new Set(['UTC', 'Etc/UTC', 'GMT', 'Etc/GMT', 'Z']);

const STRINGS = {
  en: {
    loginIntro: 'Sign in with your CalDAV user name and password.',
    loginStay: 'You stay signed in on this browser until you sign out or your CalDAV password changes.',
    username: 'User name', password: 'Password', signIn: 'Sign in', signOut: 'Sign out', signedInAs: 'Signed in as',
    sessionEnded: 'Your session has ended (signed out, or the password was changed). Please sign in again.',
    wrongLogin: 'Wrong user name or password.', tooMany: 'Too many failed attempts. Try again in {0} seconds.',
    newEvent: 'New event', refresh: 'Reload', myCalendars: 'My calendars', newCalendar: 'New calendar',
    editCalendar: 'Calendar settings', noCalendars: 'No calendars yet. Use + to create one.',
    close: 'Close', cancel: 'Cancel', save: 'Save', delete: 'Delete', copy: 'Copy', copied: 'Copied',
    titlePlaceholder: 'Title', untitled: '(No title)', calendar: 'Calendar', allDay: 'All day',
    starts: 'Starts', ends: 'Ends', timezone: 'Time zone', repeat: 'Repeat', repeatNone: 'Does not repeat',
    repeatDaily: 'Every day', repeatWeekly: 'Every week', repeatMonthly: 'Every month', repeatYearly: 'Every year',
    repeatCustom: 'Custom rule', repeatUntil: 'Until (optional)', repeatRule: 'Recurrence rule (RFC 5545)',
    reminder: 'Reminder', reminderNone: 'None', reminderAtStart: 'At start time', reminderKeep: 'Keep current reminders',
    minutesBefore: '{0} minutes before', hoursBefore: '{0} hour(s) before', daysBefore: '{0} day(s) before', weeksBefore: '{0} week(s) before',
    zoneHint: 'Times above are in {0}. Your browser shows the calendar in {1}.',
    location: 'Location', url: 'Link', notes: 'Notes', attachments: 'Attachments', addFile: 'Add file',
    noAttachments: 'No attachments.', attachAfterSave: 'Save the event first, then you can add files.',
    embedded: 'embedded in the event', uploading: 'Uploading {0}…', uploaded: 'File added.',
    confirmDeleteAttachment: 'Delete the attachment "{0}"?',
    editEvent: 'Edit event', createEvent: 'New event',
    seriesNote: 'This is a repeating event. Changes apply to every occurrence.',
    overrideNote: 'This occurrence was changed in another app. Edits here apply to the whole series; this occurrence keeps its own changes.',
    deleteOccurrence: 'Delete this occurrence', deleteSeries: 'Delete all occurrences',
    confirmDeleteEvent: 'Delete "{0}"?', confirmDeleteSeries: 'Delete every occurrence of "{0}"?',
    confirmDeleteOccurrence: 'Delete only this occurrence of "{0}"?',
    endBeforeStart: 'The end must be after the start.', missingDate: 'Please enter a start and end date.',
    missingTime: 'Please enter a start and end time.', badZone: 'Unknown time zone. Pick one from the list.',
    badRule: 'Please enter a recurrence rule, e.g. FREQ=WEEKLY;BYDAY=MO.',
    duplicate: 'This calendar already has "{0}" at the same time. Create it anyway?',
    saved: 'Saved.', deleted: 'Deleted.', changedElsewhere: 'This event was changed somewhere else. The latest version has been loaded; please try again.',
    calendarName: 'Name', color: 'Color', caldavUrl: 'CalDAV address', customColor: 'Custom color',
    caldavHint: 'Use this address with your CalDAV user name and password in other calendar apps.',
    deleteCalendar: 'Delete calendar',
    confirmDeleteCalendar: 'Delete the calendar "{0}"?', confirmDeleteCalendarEvents: 'Delete the calendar "{0}" and its {1} event(s)? This cannot be undone.',
    nameRequired: 'Please enter a name.', createCalendarFirst: 'Create a calendar first.',
    loadFailed: 'Could not load events: {0}', networkError: 'Cannot reach the server.',
  },
  zh: {
    loginIntro: '使用你的 CalDAV 用户名和密码登录。',
    loginStay: '登录后会一直保持在这个浏览器上，直到你退出登录或 CalDAV 密码被修改。',
    username: '用户名', password: '密码', signIn: '登录', signOut: '退出登录', signedInAs: '当前用户',
    sessionEnded: '登录已失效（已退出登录，或密码已被修改），请重新登录。',
    wrongLogin: '用户名或密码不对。', tooMany: '失败次数太多，请 {0} 秒后再试。',
    newEvent: '新建日程', refresh: '刷新', myCalendars: '我的日历', newCalendar: '新建日历',
    editCalendar: '日历设置', noCalendars: '还没有日历，点 + 新建一个。',
    close: '关闭', cancel: '取消', save: '保存', delete: '删除', copy: '复制', copied: '已复制',
    titlePlaceholder: '标题', untitled: '（无标题）', calendar: '日历', allDay: '全天',
    starts: '开始', ends: '结束', timezone: '时区', repeat: '重复', repeatNone: '不重复',
    repeatDaily: '每天', repeatWeekly: '每周', repeatMonthly: '每月', repeatYearly: '每年',
    repeatCustom: '自定义规则', repeatUntil: '截止日期（可不填）', repeatRule: '重复规则（RFC 5545 格式）',
    reminder: '提醒', reminderNone: '不提醒', reminderAtStart: '开始时', reminderKeep: '保留现有提醒',
    minutesBefore: '提前 {0} 分钟', hoursBefore: '提前 {0} 小时', daysBefore: '提前 {0} 天', weeksBefore: '提前 {0} 周',
    zoneHint: '上面的时间按 {0} 填写；日历页面按你浏览器的时区 {1} 显示。',
    location: '地点', url: '链接', notes: '备注', attachments: '附件', addFile: '添加文件',
    noAttachments: '没有附件。', attachAfterSave: '先保存日程，之后就能添加附件。',
    embedded: '内嵌在日程里', uploading: '正在上传 {0}…', uploaded: '已添加文件。',
    confirmDeleteAttachment: '删除附件“{0}”？',
    editEvent: '编辑日程', createEvent: '新建日程',
    seriesNote: '这是重复日程，修改会应用到每一次重复。',
    overrideNote: '这一次重复在别的应用里单独改过。这里的修改会应用到整个系列，这一次会保留它自己的改动。',
    deleteOccurrence: '只删除这一次', deleteSeries: '删除全部重复',
    confirmDeleteEvent: '删除“{0}”？', confirmDeleteSeries: '删除“{0}”的全部重复？',
    confirmDeleteOccurrence: '只删除“{0}”的这一次？',
    endBeforeStart: '结束时间要晚于开始时间。', missingDate: '请填写开始和结束日期。',
    missingTime: '请填写开始和结束时间。', badZone: '不认识这个时区，请从列表里选。',
    badRule: '请填写重复规则，例如 FREQ=WEEKLY;BYDAY=MO。',
    duplicate: '这个日历在同一时间已经有“{0}”了，仍然要新建吗？',
    saved: '已保存。', deleted: '已删除。', changedElsewhere: '这个日程刚在别处被修改过，已载入最新版本，请再试一次。',
    calendarName: '名称', color: '颜色', caldavUrl: 'CalDAV 地址', customColor: '自定义颜色',
    caldavHint: '在其他日历应用里用这个地址加上你的 CalDAV 用户名和密码即可同步。',
    deleteCalendar: '删除日历',
    confirmDeleteCalendar: '删除日历“{0}”？', confirmDeleteCalendarEvents: '删除日历“{0}”和其中的 {1} 个日程？删除后无法恢复。',
    nameRequired: '请填写名称。', createCalendarFirst: '请先新建一个日历。',
    loadFailed: '读取日程失败：{0}', networkError: '连不上服务器。',
  },
};

function t(key, ...args) {
  const text = STRINGS[LANG][key] ?? STRINGS.en[key] ?? key;
  return text.replace(/\{(\d+)\}/g, (_, i) => String(args[Number(i)] ?? ''));
}

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const enc = encodeURIComponent;

const state = {
  user: null,
  calendars: [],
  hidden: new Set(),
  fc: null,
  edit: null, // the event dialog's context
  editingCalendar: null,
};

const storage = {
  get(key) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { localStorage.setItem(key, value); } catch { /* private mode */ } },
};

/* ---------- HTTP ---------- */

class HttpError extends Error {
  constructor(status, body) {
    const message = (body && body.error && body.error.message) || (body && typeof body.detail === 'string' && body.detail)
      || (typeof body === 'string' && body) || `HTTP ${status}`;
    super(message);
    this.status = status;
    this.body = body;
    this.code = body && body.error && body.error.code;
  }
}

async function api(method, url, { json, form, headers = {}, signedOutOn401 = true } = {}) {
  // no-store: API answers carry Last-Modified, which would let the browser reuse
  // a stale copy of an event (and its old ETag) from its cache.
  const options = { method, credentials: 'same-origin', cache: 'no-store', headers: { 'X-Pocket-Web': '1', ...headers } };
  if (json !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(json);
  } else if (form) {
    options.body = form;
  }
  let response;
  try {
    response = await fetch(url, options);
  } catch {
    throw new HttpError(0, t('networkError'));
  }
  const type = response.headers.get('content-type') || '';
  const body = type.includes('application/json') ? await response.json().catch(() => null) : await response.text().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && signedOutOn401) signedOut();
    throw new HttpError(response.status, body);
  }
  return { body, headers: response.headers };
}

const calPath = (calendar) => `/api/calendars/${enc(state.user)}/${enc(calendar)}`;
const eventPath = (calendar, uid) => `${calPath(calendar)}/${enc(uid)}`;

/* ---------- Dates ---------- */

function isValidZone(zone) {
  if (!zone) return false;
  try { new Intl.DateTimeFormat('en', { timeZone: zone }); return true; } catch { return false; }
}

function displayZone(zone) {
  return zone && !UTC_ZONES.has(zone) && isValidZone(zone) ? zone : BROWSER_TZ;
}

const zoneFormatters = new Map();
function partsInZone(date, zone) {
  let format = zoneFormatters.get(zone);
  if (!format) {
    format = new Intl.DateTimeFormat('en-CA', {
      timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
    });
    zoneFormatters.set(zone, format);
  }
  const p = Object.fromEntries(format.formatToParts(date).map((part) => [part.type, part.value]));
  return { date: `${p.year}-${p.month}-${p.day}`, time: `${p.hour}:${p.minute}` };
}

const pad = (n) => String(n).padStart(2, '0');
const localDate = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;

function addDays(dateText, days) {
  const [y, m, d] = dateText.split('-').map(Number);
  const value = new Date(Date.UTC(y, m - 1, d + days));
  return `${value.getUTCFullYear()}-${pad(value.getUTCMonth() + 1)}-${pad(value.getUTCDate())}`;
}

function addMinutes(dateText, timeText, minutes) {
  const [y, m, d] = dateText.split('-').map(Number);
  const [hh, mm] = timeText.split(':').map(Number);
  const value = new Date(Date.UTC(y, m - 1, d, hh, mm + minutes));
  return {
    date: `${value.getUTCFullYear()}-${pad(value.getUTCMonth() + 1)}-${pad(value.getUTCDate())}`,
    time: `${pad(value.getUTCHours())}:${pad(value.getUTCMinutes())}`,
  };
}

/** Wall-clock date/time of a stored value as the form shows it. */
function wallClock(value, utcValue, floating, zone) {
  if (!value) return { date: '', time: '' };
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return { date: value, time: '' };
  if (floating || !utcValue) return { date: value.slice(0, 10), time: value.slice(11, 16) };
  return partsInZone(new Date(utcValue), zone);
}

/* ---------- Colors ---------- */

function calendarColor(calendar) {
  if (calendar.color) return calendar.color.slice(0, 7);
  // Stable per calendar name, so colors do not shift when calendars are added.
  let hash = 0;
  for (const char of calendar.calendar) hash = (hash * 31 + char.codePointAt(0)) % 1000003;
  return PALETTE[hash % PALETTE.length];
}

function textColorFor(hex) {
  const n = parseInt(hex.slice(1, 7), 16);
  const [r, g, b] = [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  return (0.299 * r + 0.587 * g + 0.114 * b) > 165 ? '#17212b' : '#ffffff';
}

/* ---------- Toast ---------- */

let toastTimer = null;
function toast(message, isError = false) {
  const box = $('#toast');
  box.textContent = message;
  box.classList.toggle('is-error', isError);
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, isError ? 6000 : 2500);
}

/** Show an error, except an ended session: the sign-in page already explains that. */
function reportError(error) {
  if (error && error.status === 401) return;
  toast(error.message, true);
}

/* ---------- Views: loading, login, app ---------- */

function show(view) {
  $('#loading-view').hidden = view !== 'loading';
  $('#login-view').hidden = view !== 'login';
  $('#app-view').hidden = view !== 'app';
}

function showLogin(notice) {
  for (const dialog of $$('dialog')) if (dialog.open) dialog.close();
  $('#toast').hidden = true;
  $('#login-notice').textContent = notice || '';
  $('#login-notice').hidden = !notice;
  $('#login-error').hidden = true;
  $('#login-form').reset();
  show('login');
  $('#login-username').focus();
}

function signedOut() {
  if (!state.user) return;
  state.user = null;
  showLogin(t('sessionEnded'));
}

async function boot() {
  show('loading');
  try {
    const { body } = await api('GET', '/_web/api/me', { signedOutOn401: false });
    startApp(body);
  } catch (error) {
    if (error.status === 401) showLogin();
    else { showLogin(); toast(error.message, true); }
  }
}

$('#login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $('button[type=submit]', form);
  const errorBox = $('#login-error');
  errorBox.hidden = true;
  button.disabled = true;
  try {
    await api('POST', '/_web/api/login', {
      json: { username: form.username.value.trim(), password: form.password.value },
      signedOutOn401: false,
    });
    const { body } = await api('GET', '/_web/api/me', { signedOutOn401: false });
    startApp(body);
  } catch (error) {
    errorBox.textContent = error.status === 401 ? t('wrongLogin')
      : error.status === 429 ? t('tooMany', (error.body && error.body.error && error.body.error.details && error.body.error.details.retry_after) || 60)
      : error.message;
    errorBox.hidden = false;
    form.password.select();
  } finally {
    button.disabled = false;
  }
});

$('#logout-button').addEventListener('click', async () => {
  try { await api('POST', '/_web/api/logout', { signedOutOn401: false }); } catch { /* signed out anyway */ }
  state.user = null;
  showLogin();
});

function startApp(me) {
  state.user = me.username;
  state.calendars = me.calendars;
  state.caldavUrl = me.caldav_url;
  try {
    state.hidden = new Set(JSON.parse(storage.get(`pcd.hidden.${me.username}`) || '[]'));
  } catch {
    state.hidden = new Set();
  }
  $('#current-user').textContent = me.username;
  show('app');
  renderCalendarList();
  if (!state.fc) initCalendar();
  else { state.fc.updateSize(); state.fc.refetchEvents(); }
}

async function reloadCalendars() {
  const { body } = await api('GET', '/_web/api/me');
  state.calendars = body.calendars;
  renderCalendarList();
  state.fc.refetchEvents();
}

/* ---------- Sidebar ---------- */

function renderCalendarList() {
  const list = $('#calendar-list');
  list.replaceChildren();
  for (const calendar of state.calendars) {
    const item = document.createElement('li');
    item.style.setProperty('--cal-color', calendarColor(calendar));
    const label = document.createElement('label');
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = !state.hidden.has(calendar.calendar);
    box.addEventListener('change', () => {
      if (box.checked) state.hidden.delete(calendar.calendar); else state.hidden.add(calendar.calendar);
      storage.set(`pcd.hidden.${state.user}`, JSON.stringify([...state.hidden]));
      state.fc.refetchEvents();
    });
    const name = document.createElement('span');
    name.textContent = calendar.display_name;
    name.title = calendar.display_name;
    label.append(box, name);
    const edit = document.createElement('button');
    edit.type = 'button';
    edit.className = 'icon-button small';
    edit.setAttribute('aria-label', `${t('editCalendar')}: ${calendar.display_name}`);
    edit.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><circle cx="5" cy="12" r="1.8" fill="currentColor"/><circle cx="12" cy="12" r="1.8" fill="currentColor"/><circle cx="19" cy="12" r="1.8" fill="currentColor"/></svg>';
    edit.addEventListener('click', () => openCalendarDialog(calendar));
    item.append(label, edit);
    list.append(item);
  }
  $('#no-calendars').hidden = state.calendars.length > 0;
}

const narrowQuery = window.matchMedia('(max-width: 760px)');

function setSidebar(open) {
  $('#sidebar').classList.toggle('is-open', open);
  $('#sidebar-backdrop').hidden = !open || !narrowQuery.matches;
  $('#menu-button').setAttribute('aria-expanded', String(open));
}
$('#menu-button').addEventListener('click', () => setSidebar(!$('#sidebar').classList.contains('is-open')));
$('#sidebar-backdrop').addEventListener('click', () => setSidebar(false));
$('#refresh-button').addEventListener('click', () => reloadCalendars().catch((error) => reportError(error)));
$('#new-calendar-button').addEventListener('click', () => openCalendarDialog(null));
$('#new-event-button').addEventListener('click', () => {
  const now = new Date();
  now.setMinutes(0, 0, 0);
  now.setHours(now.getHours() + 1);
  openCreateDialog(now, new Date(now.getTime() + 3600e3), false);
});

/* ---------- FullCalendar ---------- */

function toolbars() {
  return narrowQuery.matches
    ? { headerToolbar: { left: 'prev,next', center: 'title', right: 'today' }, footerToolbar: { center: 'dayGridMonth,timeGridWeek,timeGridDay,listWeek' } }
    : { headerToolbar: { left: 'prev,next today', center: 'title', right: 'dayGridMonth,timeGridWeek,timeGridDay,listWeek' }, footerToolbar: false };
}

function initCalendar() {
  const savedView = storage.get('pcd.view');
  const views = ['dayGridMonth', 'timeGridWeek', 'timeGridDay', 'listWeek'];
  state.fc = new FullCalendar.Calendar($('#calendar'), {
    locale: LANG === 'zh' ? 'zh-cn' : (navigator.language || 'en'),
    timeZone: 'local',
    initialView: views.includes(savedView) ? savedView : (narrowQuery.matches ? 'listWeek' : 'dayGridMonth'),
    ...toolbars(),
    height: '100%',
    nowIndicator: true,
    navLinks: true,
    selectable: true,
    selectMirror: true,
    selectLongPressDelay: 350,
    eventLongPressDelay: 350,
    editable: true,
    dayMaxEvents: true,
    scrollTime: '08:00:00',
    eventSources: [{ id: 'pocket', events: fetchEvents }],
    eventClassNames: (arg) => (arg.event.extendedProps.status === 'CANCELLED' ? ['is-cancelled'] : []),
    eventDidMount: (arg) => {
      const where = arg.event.extendedProps.location;
      if (where) arg.el.title = `${arg.event.title} · ${where}`;
    },
    select: (info) => {
      state.fc.unselect();
      openCreateDialog(info.start, info.end, info.allDay);
    },
    eventClick: (info) => {
      info.jsEvent.preventDefault();
      openEditDialog(info.event).catch((error) => reportError(error));
    },
    eventDrop: moveEvent,
    eventResize: moveEvent,
    datesSet: (info) => storage.set('pcd.view', info.view.type),
  });
  state.fc.render();
  narrowQuery.addEventListener('change', () => {
    const bars = toolbars();
    state.fc.setOption('headerToolbar', bars.headerToolbar);
    state.fc.setOption('footerToolbar', bars.footerToolbar);
    setSidebar(false);
  });
}

async function fetchEvents(info, success, failure) {
  if (!state.user) { success([]); return; }
  try {
    const visible = state.calendars.filter((calendar) => !state.hidden.has(calendar.calendar));
    const lists = await Promise.all(visible.map((calendar) => fetchCalendarRange(calendar, info.startStr, info.endStr)));
    success(lists.flat());
  } catch (error) {
    if (error.status !== 401) toast(t('loadFailed', error.message), true);
    failure(error);
  }
}

async function fetchCalendarRange(calendar, from, to) {
  const items = [];
  let cursor = null;
  do {
    const query = new URLSearchParams({ from, to, expand_recurrence: 'true', tz: BROWSER_TZ, limit: '1000' });
    if (cursor) query.set('cursor', cursor);
    const { body } = await api('GET', `${calPath(calendar.calendar)}/events?${query}`);
    items.push(...body.items);
    cursor = body.truncated ? body.next_cursor : null;
  } while (cursor);
  const color = calendarColor(calendar);
  return items.map((item) => ({
    id: `${item.calendar}\u0000${item.uid}\u0000${item.recurrence_id || ''}`,
    title: item.summary || t('untitled'),
    start: item.all_day ? item.dtstart : item.start_utc,
    end: item.all_day ? item.dtend : item.end_utc,
    allDay: item.all_day,
    backgroundColor: color,
    borderColor: color,
    textColor: textColorFor(color),
    // A drag would move a whole series, which is rarely what people expect.
    editable: !item.is_recurring && !item.is_override,
    extendedProps: {
      calendar: item.calendar,
      uid: item.uid,
      etag: item.etag,
      tzid: item.tzid,
      isRecurring: item.is_recurring,
      isOverride: item.is_override,
      recurrenceId: item.recurrence_id,
      status: item.status,
      location: item.location,
    },
  }));
}

async function moveEvent(info) {
  const event = info.event;
  const props = event.extendedProps;
  let payload;
  if (event.allDay) {
    const start = localDate(event.start);
    payload = { start, end: event.end ? localDate(event.end) : addDays(start, 1) };
  } else {
    const zone = displayZone(props.tzid);
    const end = event.end || new Date(event.start.getTime() + 3600e3);
    const s = partsInZone(event.start, zone);
    const e = partsInZone(end, zone);
    payload = { start: `${s.date}T${s.time}:00`, end: `${e.date}T${e.time}:00`, timezone: zone };
  }
  try {
    await api('PATCH', eventPath(props.calendar, props.uid), { json: payload, headers: { 'If-Match': props.etag } });
    toast(t('saved'));
  } catch (error) {
    info.revert();
    toast(error.status === 412 ? t('changedElsewhere') : error.message, true);
  }
  state.fc.refetchEvents();
}

/* ---------- Event dialog ---------- */

const eventDialog = $('#event-dialog');
const eventForm = $('#event-form');

function fillReminderOptions() {
  for (const option of $$('select[name=alarm] option', eventForm)) {
    const minutes = Number(option.value);
    if (!option.value || option.value === 'keep' || minutes === 0) continue;
    option.textContent = minutes % 10080 === 0 ? t('weeksBefore', minutes / 10080)
      : minutes % 1440 === 0 ? t('daysBefore', minutes / 1440)
        : minutes % 60 === 0 ? t('hoursBefore', minutes / 60)
          : t('minutesBefore', minutes);
  }
}

function fillZoneList() {
  const list = $('#timezone-list');
  let zones = [];
  try { zones = Intl.supportedValuesOf('timeZone'); } catch { zones = [BROWSER_TZ, 'UTC']; }
  list.replaceChildren(...zones.map((zone) => Object.assign(document.createElement('option'), { value: zone })));
}

function formValues() {
  const f = eventForm;
  return {
    summary: f.summary.value.trim(),
    calendar: f.calendar.value,
    all_day: f.all_day.checked,
    start_date: f.start_date.value,
    start_time: f.start_time.value,
    end_date: f.end_date.value,
    end_time: f.end_time.value,
    timezone: f.timezone.value.trim(),
    repeat: f.repeat.value,
    until: f.until.value,
    rrule: f.rrule.value.trim(),
    alarm: f.alarm.value,
    location: f.location.value.trim(),
    url: f.url.value.trim(),
    description: f.description.value.replace(/\s+$/, ''),
  };
}

function updateFormVisibility() {
  const f = eventForm;
  const allDay = f.all_day.checked;
  for (const field of $$('.time-field', f)) field.hidden = allDay;
  const zone = f.timezone.value.trim();
  $('#zone-hint').textContent = t('zoneHint', zone, BROWSER_TZ);
  $('#zone-hint').hidden = allDay || !zone || zone === BROWSER_TZ;
  $('.repeat-until', f).hidden = !f.repeat.value || f.repeat.value === 'custom';
  $('.repeat-custom', f).hidden = f.repeat.value !== 'custom';
}

eventForm.all_day.addEventListener('change', () => {
  const f = eventForm;
  if (!f.all_day.checked && !f.start_time.value) {
    f.start_time.value = '09:00';
    f.end_time.value = '10:00';
    if (f.end_date.value < f.start_date.value) f.end_date.value = f.start_date.value;
  }
  updateFormVisibility();
});
eventForm.timezone.addEventListener('input', updateFormVisibility);
eventForm.repeat.addEventListener('change', () => {
  if (eventForm.repeat.value === 'custom' && !eventForm.rrule.value) eventForm.rrule.value = 'FREQ=WEEKLY';
  updateFormVisibility();
});

// Keep the end after the start when the start moves (like most calendar apps).
let previousStart = null;
function rememberStart() { previousStart = { date: eventForm.start_date.value, time: eventForm.start_time.value }; }
function shiftEnd() {
  const f = eventForm;
  if (!previousStart || !previousStart.date || !f.start_date.value || !f.end_date.value) { rememberStart(); return; }
  const dayDelta = Math.round((Date.parse(f.start_date.value) - Date.parse(previousStart.date)) / 86400e3);
  if (f.all_day.checked || !f.start_time.value || !previousStart.time || !f.end_time.value) {
    if (dayDelta) f.end_date.value = addDays(f.end_date.value, dayDelta);
  } else {
    const toMinutes = (text) => Number(text.slice(0, 2)) * 60 + Number(text.slice(3, 5));
    const delta = dayDelta * 1440 + toMinutes(f.start_time.value) - toMinutes(previousStart.time);
    const moved = addMinutes(f.end_date.value, f.end_time.value, delta);
    f.end_date.value = moved.date;
    f.end_time.value = moved.time;
  }
  rememberStart();
}
eventForm.start_date.addEventListener('change', shiftEnd);
eventForm.start_time.addEventListener('change', shiftEnd);

function parseRule(rule, zone) {
  if (!rule) return { repeat: '', until: '', rrule: '' };
  const parts = Object.fromEntries(rule.split(';').map((part) => part.split('=')));
  const keys = Object.keys(parts).filter((key) => !(key === 'INTERVAL' && parts[key] === '1'));
  if (SIMPLE_FREQS.includes(parts.FREQ) && keys.every((key) => key === 'FREQ' || key === 'UNTIL')) {
    let until = '';
    const raw = parts.UNTIL || '';
    if (/^\d{8}$/.test(raw)) until = `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}`;
    else if (/^\d{8}T\d{6}Z$/.test(raw)) {
      const iso = `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}T${raw.slice(9, 11)}:${raw.slice(11, 13)}:${raw.slice(13, 15)}Z`;
      until = partsInZone(new Date(iso), zone).date;
    } else if (/^\d{8}T\d{6}$/.test(raw)) until = `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}`;
    return { repeat: parts.FREQ, until, rrule: rule };
  }
  return { repeat: 'custom', until: '', rrule: rule };
}

function fillCalendarSelect(selected, disabled) {
  const select = eventForm.calendar;
  select.replaceChildren(...state.calendars.map((calendar) => Object.assign(document.createElement('option'), {
    value: calendar.calendar, textContent: calendar.display_name,
  })));
  select.value = selected;
  select.disabled = disabled;
}

function setEventError(message) {
  $('#event-error').textContent = message || '';
  $('#event-error').hidden = !message;
}

function openCreateDialog(start, end, allDay) {
  if (!state.calendars.length) {
    toast(t('createCalendarFirst'), true);
    openCalendarDialog(null);
    return;
  }
  const visible = state.calendars.filter((calendar) => !state.hidden.has(calendar.calendar));
  const last = storage.get(`pcd.lastCalendar.${state.user}`);
  const pick = visible.find((calendar) => calendar.calendar === last) || visible[0] || state.calendars[0];
  eventForm.reset();
  fillCalendarSelect(pick.calendar, false);
  const f = eventForm;
  f.all_day.checked = allDay;
  if (allDay) {
    f.start_date.value = localDate(start);
    f.end_date.value = addDays(localDate(end || start), end ? -1 : 0);
    if (f.end_date.value < f.start_date.value) f.end_date.value = f.start_date.value;
  } else {
    const s = partsInZone(start, BROWSER_TZ);
    const e = partsInZone(end || new Date(start.getTime() + 3600e3), BROWSER_TZ);
    f.start_date.value = s.date; f.start_time.value = s.time;
    f.end_date.value = e.date; f.end_time.value = e.time;
  }
  f.timezone.value = BROWSER_TZ;
  $('option[value=keep]', f).hidden = true;
  state.edit = { mode: 'create' };
  $('#event-dialog-title').textContent = t('createEvent');
  $('#series-note').hidden = true;
  $('#delete-event-button').hidden = true;
  $('#delete-occurrence-button').hidden = true;
  $('#attachments-section').hidden = false;
  $('#attachment-list').replaceChildren();
  $('#no-attachments').textContent = t('attachAfterSave');
  $('#no-attachments').hidden = false;
  $('#attachment-input').disabled = true;
  $('#attachment-input').parentElement.hidden = true;
  setEventError('');
  updateFormVisibility();
  rememberStart();
  eventDialog.showModal();
  f.summary.focus();
}

async function openEditDialog(fcEvent) {
  const props = fcEvent.extendedProps;
  const { body: event } = await api('GET', `${eventPath(props.calendar, props.uid)}?format=json`);
  const zone = displayZone(event.timezone);
  const f = eventForm;
  f.reset();
  fillCalendarSelect(props.calendar, true);
  f.summary.value = event.summary || '';
  f.all_day.checked = event.all_day;
  const start = wallClock(event.start, event.start_utc, event.floating, zone);
  const end = wallClock(event.end, event.end_utc, event.floating, zone);
  f.start_date.value = start.date;
  f.start_time.value = start.time;
  f.end_date.value = event.all_day && end.date ? addDays(end.date, -1) : (end.date || start.date);
  f.end_time.value = end.time || start.time;
  f.timezone.value = zone;
  const rule = parseRule(event.rrule, zone);
  f.repeat.value = rule.repeat;
  f.until.value = rule.until;
  f.rrule.value = rule.repeat === 'custom' ? rule.rrule : '';
  const alarms = event.alarms || [];
  const keep = $('option[value=keep]', f);
  keep.hidden = true;
  if (alarms.length === 1 && alarms[0].minutes_before !== undefined
      && $$('select[name=alarm] option', f).some((option) => option.value === String(alarms[0].minutes_before))) {
    f.alarm.value = String(alarms[0].minutes_before);
  } else if (alarms.length) {
    keep.hidden = false;
    f.alarm.value = 'keep';
  } else {
    f.alarm.value = '';
  }
  f.location.value = event.location || '';
  f.url.value = event.url || '';
  f.description.value = event.description || '';
  state.edit = {
    mode: 'edit',
    calendar: props.calendar,
    uid: props.uid,
    etag: event.etag,
    recurring: Boolean(event.rrule) || props.isRecurring,
    recurrenceId: props.recurrenceId,
    occurrenceStart: fcEvent.start,
    occurrenceAllDay: fcEvent.allDay,
    zone,
    floating: event.floating,
    title: event.summary || t('untitled'),
    original: null,
  };
  $('#event-dialog-title').textContent = t('editEvent');
  const note = $('#series-note');
  note.textContent = props.isOverride ? t('overrideNote') : t('seriesNote');
  note.hidden = !state.edit.recurring;
  $('#delete-event-button').hidden = false;
  $('#delete-event-button').textContent = state.edit.recurring ? t('deleteSeries') : t('delete');
  $('#delete-occurrence-button').hidden = !(state.edit.recurring && props.recurrenceId);
  $('#attachments-section').hidden = false;
  $('#attachment-input').disabled = false;
  $('#attachment-input').parentElement.hidden = false;
  $('#no-attachments').textContent = t('noAttachments');
  setEventError('');
  updateFormVisibility();
  rememberStart();
  state.edit.original = formValues();
  eventDialog.showModal();
  loadAttachments().catch((error) => reportError(error));
}

/** Validated start/end/timezone from the form, in the API's JSON format. */
function formTiming(values) {
  if (!values.start_date || !values.end_date) throw new Error(t('missingDate'));
  if (values.all_day) {
    const end = addDays(values.end_date, 1);
    if (end <= values.start_date) throw new Error(t('endBeforeStart'));
    return { start: values.start_date, end };
  }
  if (!values.start_time || !values.end_time) throw new Error(t('missingTime'));
  if (!isValidZone(values.timezone)) throw new Error(t('badZone'));
  const start = `${values.start_date}T${values.start_time}:00`;
  const end = `${values.end_date}T${values.end_time}:00`;
  if (end <= start) throw new Error(t('endBeforeStart'));
  return { start, end, timezone: values.timezone };
}

function formRule(values) {
  if (!values.repeat) return null;
  if (values.repeat === 'custom') {
    if (!/^FREQ=/i.test(values.rrule)) throw new Error(t('badRule'));
    return values.rrule.replace(/^RRULE:/i, '');
  }
  return values.until ? `FREQ=${values.repeat};UNTIL=${values.until}` : `FREQ=${values.repeat}`;
}

function formAlarms(values) {
  return values.alarm === '' ? [] : [{ minutes_before: Number(values.alarm) }];
}

eventForm.addEventListener('submit', async (submitEvent) => {
  submitEvent.preventDefault();
  const values = formValues();
  const button = $('#save-event-button');
  setEventError('');
  let payload;
  try {
    payload = buildPayload(values);
  } catch (error) {
    setEventError(error.message);
    return;
  }
  button.disabled = true;
  try {
    if (state.edit.mode === 'create') {
      await createEvent(values.calendar, payload);
      storage.set(`pcd.lastCalendar.${state.user}`, values.calendar);
    } else if (Object.keys(payload).length) {
      await api('PATCH', eventPath(state.edit.calendar, state.edit.uid), { json: payload, headers: { 'If-Match': state.edit.etag } });
    }
    eventDialog.close();
    toast(t('saved'));
    state.fc.refetchEvents();
  } catch (error) {
    if (error.status === 412) {
      eventDialog.close();
      toast(t('changedElsewhere'), true);
      state.fc.refetchEvents();
    } else if (error.code !== 'cancelled') {
      setEventError(error.message);
    }
  } finally {
    button.disabled = false;
  }
});

function buildPayload(values) {
  if (state.edit.mode === 'create') {
    const payload = { summary: values.summary || null, ...formTiming(values), on_duplicate: 'error' };
    const rule = formRule(values);
    if (rule) payload.rrule = rule;
    if (values.alarm !== '') payload.alarms = formAlarms(values);
    for (const key of ['location', 'url', 'description']) if (values[key]) payload[key] = values[key];
    if (!payload.summary) delete payload.summary;
    return payload;
  }
  const before = state.edit.original;
  const changed = (...keys) => keys.some((key) => values[key] !== before[key]);
  const payload = {};
  if (changed('summary')) payload.summary = values.summary || null;
  if (changed('all_day', 'start_date', 'start_time', 'end_date', 'end_time', 'timezone')) Object.assign(payload, formTiming(values));
  if (changed('repeat', 'until', 'rrule')) payload.rrule = formRule(values);
  if (changed('alarm') && values.alarm !== 'keep') payload.alarms = formAlarms(values);
  for (const key of ['location', 'url', 'description']) if (changed(key)) payload[key] = values[key] || null;
  return payload;
}

async function createEvent(calendar, payload) {
  try {
    await api('POST', `${calPath(calendar)}/events`, { json: payload });
  } catch (error) {
    if (error.code !== 'duplicate_event') throw error;
    if (!window.confirm(t('duplicate', payload.summary || t('untitled')))) {
      const cancelled = new Error('cancelled');
      cancelled.code = 'cancelled';
      throw cancelled;
    }
    await api('POST', `${calPath(calendar)}/events`, { json: { ...payload, on_duplicate: 'allow' } });
  }
}

$('#delete-event-button').addEventListener('click', async () => {
  const edit = state.edit;
  const question = edit.recurring ? t('confirmDeleteSeries', edit.title) : t('confirmDeleteEvent', edit.title);
  if (!window.confirm(question)) return;
  try {
    await api('DELETE', eventPath(edit.calendar, edit.uid), { headers: { 'If-Match': edit.etag } });
    eventDialog.close();
    toast(t('deleted'));
  } catch (error) {
    if (error.status === 412) { eventDialog.close(); toast(t('changedElsewhere'), true); } else setEventError(error.message);
  }
  state.fc.refetchEvents();
});

$('#delete-occurrence-button').addEventListener('click', async () => {
  const edit = state.edit;
  if (!window.confirm(t('confirmDeleteOccurrence', edit.title))) return;
  // EXDATE uses the occurrence's original start, as wall-clock time in the event's zone.
  let exdate;
  const rid = edit.recurrenceId;
  if (/^\d{4}-\d{2}-\d{2}$/.test(rid)) exdate = rid;
  else if (edit.floating || !/(Z|[+-]\d{2}:\d{2})$/.test(rid)) exdate = rid.slice(0, 19);
  else {
    const p = partsInZone(new Date(rid), edit.zone);
    exdate = `${p.date}T${p.time}:${rid.slice(17, 19) || '00'}`;
  }
  const payload = { add_exdates: [exdate] };
  if (!edit.floating && exdate.length > 10) payload.timezone = edit.zone;
  try {
    await api('PATCH', eventPath(edit.calendar, edit.uid), { json: payload, headers: { 'If-Match': edit.etag } });
    eventDialog.close();
    toast(t('deleted'));
  } catch (error) {
    if (error.status === 412) { eventDialog.close(); toast(t('changedElsewhere'), true); } else setEventError(error.message);
  }
  state.fc.refetchEvents();
});

for (const button of $$('[data-close]')) {
  button.addEventListener('click', () => button.closest('dialog').close());
}

/* ---------- Attachments ---------- */

function formatSize(bytes) {
  if (bytes == null) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

async function loadAttachments() {
  const edit = state.edit;
  const { body } = await api('GET', `${eventPath(edit.calendar, edit.uid)}/attachments`);
  if (state.edit !== edit) return;
  const list = $('#attachment-list');
  list.replaceChildren();
  for (const item of body.attachments) {
    const row = document.createElement('li');
    const name = item.filename || (item.uri ? item.uri.split('/').pop() : 'attachment');
    if (item.managed && item.id) {
      const link = document.createElement('a');
      link.href = `${eventPath(edit.calendar, edit.uid)}/attachments/${enc(item.id)}`;
      link.textContent = name;
      link.setAttribute('download', name);
      row.append(link);
    } else if (item.uri && /^https?:\/\//i.test(item.uri)) {
      const link = document.createElement('a');
      link.href = item.uri;
      link.textContent = name;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      row.append(link);
    } else {
      const text = document.createElement('span');
      text.className = 'name';
      text.textContent = item.inline ? `${name} (${t('embedded')})` : name;
      row.append(text);
    }
    const size = document.createElement('span');
    size.className = 'muted small';
    size.textContent = formatSize(item.size);
    row.append(size);
    if (item.managed && item.id) {
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'icon-button small';
      remove.setAttribute('aria-label', `${t('delete')}: ${name}`);
      remove.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>';
      remove.addEventListener('click', () => deleteAttachment(item.id, name));
      row.append(remove);
    }
    list.append(row);
  }
  $('#no-attachments').hidden = body.attachments.length > 0;
}

async function deleteAttachment(id, name) {
  const edit = state.edit;
  if (!window.confirm(t('confirmDeleteAttachment', name))) return;
  try {
    const { body } = await api('DELETE', `${eventPath(edit.calendar, edit.uid)}/attachments/${enc(id)}`, { headers: { 'If-Match': edit.etag } });
    edit.etag = body.etag;
    toast(t('deleted'));
    await loadAttachments();
    state.fc.refetchEvents();
  } catch (error) {
    toast(error.status === 412 ? t('changedElsewhere') : error.message, true);
  }
}

$('#attachment-input').addEventListener('change', async (changeEvent) => {
  const input = changeEvent.currentTarget;
  const edit = state.edit;
  const files = Array.from(input.files || []);
  input.value = '';
  for (const file of files) {
    toast(t('uploading', file.name));
    const form = new FormData();
    form.append('file', file, file.name);
    try {
      const { headers } = await api('POST', `${eventPath(edit.calendar, edit.uid)}/attachments`, { form });
      // The upload changes the event; keep its new ETag so a later save is not refused.
      edit.etag = headers.get('ETag') || edit.etag;
      toast(t('uploaded'));
    } catch (error) {
      toast(`${file.name}: ${error.message}`, true);
    }
  }
  await loadAttachments().catch((error) => reportError(error));
  state.fc.refetchEvents();
});

/* ---------- Calendar dialog ---------- */

const calendarDialog = $('#calendar-dialog');
const calendarForm = $('#calendar-form');
let selectedColor = PALETTE[0];

function renderSwatches() {
  const box = $('#color-swatches');
  box.replaceChildren();
  for (const color of PALETTE) {
    const swatch = document.createElement('button');
    swatch.type = 'button';
    swatch.className = 'swatch';
    swatch.style.setProperty('--swatch', color);
    swatch.setAttribute('aria-label', color);
    swatch.setAttribute('aria-pressed', String(color.toLowerCase() === selectedColor.toLowerCase()));
    swatch.addEventListener('click', () => { selectedColor = color; renderSwatches(); });
    box.append(swatch);
  }
  const custom = document.createElement('input');
  custom.type = 'color';
  custom.value = selectedColor;
  custom.title = t('customColor');
  custom.setAttribute('aria-label', t('customColor'));
  custom.addEventListener('input', () => {
    selectedColor = custom.value;
    for (const swatch of $$('.swatch', box)) swatch.setAttribute('aria-pressed', 'false');
  });
  box.append(custom);
}

function setCalendarError(message) {
  $('#calendar-error').textContent = message || '';
  $('#calendar-error').hidden = !message;
}

function openCalendarDialog(calendar) {
  state.editingCalendar = calendar;
  calendarForm.reset();
  setCalendarError('');
  $('#calendar-dialog-title').textContent = calendar ? t('editCalendar') : t('newCalendar');
  calendarForm.display_name.value = calendar ? calendar.display_name : '';
  selectedColor = calendar ? calendarColor(calendar) : PALETTE[state.calendars.length % PALETTE.length];
  renderSwatches();
  $('#caldav-url-block').hidden = !calendar;
  $('#caldav-url').value = calendar ? calendar.caldav_url : '';
  $('#delete-calendar-button').hidden = !calendar;
  setSidebar(false);
  calendarDialog.showModal();
  calendarForm.display_name.focus();
}

calendarForm.addEventListener('submit', async (submitEvent) => {
  submitEvent.preventDefault();
  const name = calendarForm.display_name.value.trim();
  if (!name) { setCalendarError(t('nameRequired')); return; }
  const calendar = state.editingCalendar;
  try {
    if (calendar) {
      await api('PATCH', `/_web/api/calendars/${enc(calendar.calendar)}`, { json: { display_name: name, color: selectedColor } });
    } else {
      await api('POST', '/_web/api/calendars', { json: { display_name: name, color: selectedColor } });
    }
    calendarDialog.close();
    toast(t('saved'));
    await reloadCalendars();
  } catch (error) {
    setCalendarError(error.message);
  }
});

$('#delete-calendar-button').addEventListener('click', async () => {
  const calendar = state.editingCalendar;
  const question = calendar.event_count
    ? t('confirmDeleteCalendarEvents', calendar.display_name, calendar.event_count)
    : t('confirmDeleteCalendar', calendar.display_name);
  if (!window.confirm(question)) return;
  try {
    await api('DELETE', `${calPath(calendar.calendar)}?force=true`);
    calendarDialog.close();
    toast(t('deleted'));
    await reloadCalendars();
  } catch (error) {
    setCalendarError(error.message);
  }
});

$('#copy-url-button').addEventListener('click', async () => {
  const field = $('#caldav-url');
  try {
    await navigator.clipboard.writeText(field.value);
  } catch {
    field.select();
    document.execCommand('copy');
  }
  toast(t('copied'));
});

/* ---------- Start ---------- */

function translatePage() {
  document.documentElement.lang = LANG === 'zh' ? 'zh-CN' : 'en';
  for (const node of $$('[data-i18n]')) node.textContent = t(node.dataset.i18n);
  for (const node of $$('[data-i18n-placeholder]')) node.placeholder = t(node.dataset.i18nPlaceholder);
  for (const node of $$('[data-i18n-label]')) {
    node.setAttribute('aria-label', t(node.dataset.i18nLabel));
    node.title = t(node.dataset.i18nLabel);
  }
  fillReminderOptions();
  fillZoneList();
}

// Pick up changes made elsewhere (phone, other apps) when the tab comes back.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && state.user && state.fc && !eventDialog.open) state.fc.refetchEvents();
});

translatePage();
boot();
