/* ===== 账户与预算页：预算卡 + 账户卡片网格，数据范围跟随顶栏范围条（月/年/自定义/全部） ===== */
function accScopeInfo(){
  const sc = appScope();
  if(sc === "all") return {from: "", to: "", label: "全部"};
  const r = curStatRange();
  // /api/accounts 后端按 date < to 排他：to 的翻译走 stats.js rangeDto 单源（排他界原样；
  // 仅自定义区间的裸截止日转次日），否则截止日当天消费漏计。
  // 预算折算的月数（net_expense/months）由服务端随区间一并下发（db.range_months 单源），
  // 前端不再各算一份
  return {from: r.from, to: rangeDto(r), label: ymLabel(r.label)};
}

/* mkEditToggle 定义在 shared-lite.js（与设置页/catmgr 抽屉共用单源） */
const accEdit = mkEditToggle("accEditBtn", () => accLoad());
let accRows = [];   // accLoad 最近一次拉取的账户行（delAcc 弹确认框取名字/笔数用）

/* ===== 账户卡片图标与配色 =====
   认出的银行用品牌色块 + 核心字白字：常用的大行和平台写在这里（正则），城商行、农商行
   和少数常见外资行在 banks.js 数据表（色值取自各行行标的主色）；微信气泡 / 支付宝「支」
   手绘；认不出的按名称固定取马卡龙色（同名恒定，切深浅主题自动换档）+ 关键词图形图标。
   品牌色块不随主题切换（白字在两种底上对比都够）；占比条与色块同色 */
const ACC_BRANDS = [
  {re:/农业|农行/, c:"#319C42", t:"农"},
  {re:/工商|工行/, c:"#C7000B", t:"工"},
  {re:/中国银行|中行/, c:"#B5111B", t:"中"},
  {re:/建设|建行/, c:"#0066B3", t:"建"},
  {re:/交通|交行/, c:"#003F88", t:"交"},
  {re:/邮储|邮政/, c:"#007D3C", t:"邮"},
  {re:/招商|招行/, c:"#E60012", t:"招"},
  {re:/浦发/, c:"#0A3F8C", t:"浦"},
  {re:/中信/, c:"#C8102E", t:"信"},
  {re:/民生/, c:"#0072BC", t:"民"},
  {re:/光大/, c:"#6E2585", t:"光"},
  {re:/兴业/, c:"#0061AA", t:"兴"},
  {re:/华夏/, c:"#D5001C", t:"华"},
  {re:/平安/, c:"#ED6D00", t:"平"},
  {re:/广发/, c:"#C41230", t:"广"},
  {re:/浙商/, c:"#9D1D27", t:"浙"},
  {re:/北京银行/, c:"#C6001F", t:"京"},
  {re:/上海银行/, c:"#008C3C", t:"沪"},
  {re:/微信/, c:"#07C160", svg:'<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.38 8.38 0 0 1-8.5 8.5 8.7 8.7 0 0 1-3.9-.9L3 21l1.9-5.1a8.7 8.7 0 0 1-.9-3.9 8.38 8.38 0 0 1 8.5-8.5 8.38 8.38 0 0 1 8.5 8.5z"/></svg>'},
  {re:/支付宝|花呗/, c:"#1677FF", t:"支"},
];
const ACC_MK = ["mint","blue","peach","pink","purple","butter","teal","gray"];
/* 认不出的账户按名称关键词给图形图标，最后一条接住其余（/^/ 对空字符串也成立） */
const ACC_ICONS = [
  [/银行|储蓄|卡|信用/, '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="2" y="5" width="20" height="14" rx="2"/><path d="M2 10h20"/></svg>'],
  [/现金|纸币/, '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="2" y="6" width="20" height="12" rx="2"/><circle cx="12" cy="12" r="2.5"/></svg>'],
  [/手机|pay/i, '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="7" y="2" width="10" height="20" rx="2"/><path d="M11 18h2"/></svg>'],
  [/^/, '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12V7H5a2 2 0 0 1 0-4h14v4"/><path d="M3 5v14a2 2 0 0 0 2 2h16v-5"/><path d="M18 12a2 2 0 0 0 0 4h4v-4Z"/></svg>'],
];
/* 色块构造：白字/白描图标 inner 叠品牌色，占比条同色（银行/平台为固定 hex） */
const accBadgeOf = (inner, color) => ({ic:`<span class="acc-ic" style="background:${color}">${inner}</span>`, bar:color});
function accBadge(name){
  // 「公交卡」「一卡通」是交通卡：名字里带着「交通」「北京」这样的词，也不是那家银行
  const transit = /公交|一卡通/.test(name);
  const b = transit ? null : ACC_BRANDS.find(x => x.re.test(name));
  if(b) return accBadgeOf(b.svg || `<b>${b.t}</b>`, b.c);
  // banks.js 数据表：命中多家时取匹配上的最长那个词所属的那家——同城的「XX银行」和
  // 「XX农商」都带短词「XX」，靠长短分清，不依赖表里的先后
  let bk = null, hit = 0;
  if(!transit) for(const e of ACC_BANKS) for(const k of e[0]){
    if(name.includes(k) && k.length > hit){ bk = e; hit = k.length; }
  }
  if(bk) return accBadgeOf(`<b>${bk[1]}</b>`, bk[2]);
  // 认不出的账户：马卡龙色系按名称哈希取（同名恒定）；色块浅底、图标、占比条用的是同一
  // 色系的三档 CSS 变量，随主题换档——和上面两个分支的固定色值不同，所以单独构造
  let h = 0;
  for(const ch of name) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  const mk = ACC_MK[h % ACC_MK.length];
  const icon = ACC_ICONS.find(([re]) => re.test(name))[1];
  return {ic:`<span class="acc-ic" style="background:var(--m-${mk}-50);color:var(--m-${mk})">${icon}</span>`, bar:`var(--m-${mk})`};
}
let bdgDirty = false;   // 预算输入框被用户改过（input 置位）：他端改预算/切账本回填时不覆盖正在编辑的草稿
$("#bdg_amt").oninput = () => { bdgDirty = true; };
async function accLoad(){
  const sc = ledgerScope();   // 账本身份守卫（ledgerScope 单源）：旧账本账户表的迟到响应不渲染
  const r = accScopeInfo();
  const resp = await scopeApi(`/api/accounts?ledger=${sc.id}` + (r.from ? `&from=${r.from}&to=${r.to}` : ""));
  if(!sc.isCurrent()) return;
  accRows = resp.items;
  const spendSum = accRenderCards(accRows, r.label);
  const cur = await curLedger();
  if(!sc.isCurrent()) return;   // 账本行加载期间切了账本：旧账本的预算值不回填
  accRenderBudget(cur, resp, r.label, spendSum);
}
/* 单张账户卡。消费金额 = 所选范围净支出（支出 − 退款回账；收入/转账不计）；占比条与色块同色 */
function accCardHtml(a, spendSum){
  const bd = accBadge(a.name);
  const zero = !(a.spend > 0);
  // 占比：负净支出（退款大于支出）按 0 算
  const pct = spendSum > 0 ? Math.max(0, Math.min(100, Math.round((a.spend || 0) / spendSum * 100))) : 0;
  const edit = accEdit.on && !isRo();   // 只读账本：之前点过「编辑」再切过来（按钮已隐藏），卡上也不出删除键
  return `<div class="acc-cell${edit ? " edit" : ""}">${edit ? `<button class="acc-del" title="删除" onclick="delAcc(${a.id})">✕</button>` : ""}
    <div class="acc-cell-top">${bd.ic}<span class="acc-name" title="${esc(a.name)}">${esc(a.name)}</span></div>
    <div class="acc-amt num${zero ? " acc-zero" : " c-exp"}">${curSym()}${fmt(a.spend || 0)}</div>
    <div class="acc-foot"><span class="sub">${zero ? "本期无消费" : `本期消费 · 占 ${pct}%`}</span>
    <div class="acc-share"><i style="width:${pct}%;background:${bd.bar}"></i></div></div></div>`;
}
/* 账户卡片区：第一张是消费合计，后面每个账户一张。返回范围内各账户消费的合计（分） */
function accRenderCards(as, label){
  const spendSum = as.reduce((s, a) => s + (a.spend || 0), 0);
  $("#accCards").innerHTML =
    `<div class="acc-cell acc-sum"><div class="sub">${label}消费合计</div><div class="acc-amt num">${curSym()}${fmt(spendSum)}</div><div class="acc-foot"><span class="sub">${as.length} 个账户</span></div></div>`
    + as.map(a => accCardHtml(a, spendSum)).join("");
  return spendSum;
}
/* 预算卡：已消费、剩余、进度条和口径说明 */
function accRenderBudget(cur, resp, label, spendSum){
  const hasBudget = !!(cur && cur.budget);
  if(cur && !bdgDirty) $("#bdg_amt").value = cur.budget ? fmt(cur.budget) : "";   // 未编辑时跟随最新预算（含他端改动与清零），编辑中不覆盖
  // 区间净支出与预算折算月数由服务端随区间下发（net_expense 含未选账户支出；「全部」
  // 范围不带区间参数、没有这两项，按各账户 spend 合计展示——口径差异见端点注释）
  const spend = resp.net_expense !== undefined ? resp.net_expense : spendSum;
  const months = resp.months || 0;
  // 设了预算、且范围能按月折算（「全部」范围没有月数）才显示进度
  const showProg = hasBudget && months > 0;
  const budget = showProg ? cur.budget * months : 0;
  const pct = showProg ? Math.round(spend / budget * 100) : 0;
  const over = showProg && spend > budget;   // 直接比金额：按四舍五入后的百分比判，超支不到 0.5% 会漏判
  const rest = $("#acc_bdg_rest");
  $(".acc-bdg").classList.toggle("over", over);   // .over：进度条与剩余金额一并变红
  $("#acc_bdg_barwrap").style.display = showProg ? "" : "none";
  $("#acc_bdg_foot").style.display = showProg ? "" : "none";
  $("#acc_bdg_lbl").textContent = `${label}已消费`;
  $("#acc_bdg_spend").textContent = `${curSym()}${fmt(spend)}`;
  $("#acc_bdg_rest_lbl").textContent = over ? "已超支" : "剩余可用";
  rest.textContent = showProg ? `${curSym()}${fmt(Math.abs(budget - spend))}` : hasBudget ? "—" : "未设置预算";
  rest.style.color = hasBudget ? "" : "var(--muted)";   // 没设预算时「未设置预算」用灰字；超支的红由 .over 给
  $("#bdg_stat").textContent = !showProg ? (hasBudget ? "「全部」范围不按预算折算" : "")
    : months > 1 ? "范围跨多个月，预算按「月预算 × 月数」折算" : "";
  if(showProg){
    $("#acc_bdg_bar").style.width = Math.min(pct, 100) + "%";
    $("#acc_bdg_foot").innerHTML =
      `<span class="sub">${over ? `已超支 ${pct - 100}%` : `已用 ${pct}%`}</span>` +
      `<span class="sub">预算 ${curSym()}${fmt(budget)}${months > 1 ? `（月预算×${months}）` : " / 月"}</span>`;
  }
}
async function saveBudget(){
  // 预算是账本级共享设置：独立端点，共享成员也可改（名称/币种仍 owner-only）
  await apiSend(`/api/ledgers/${lid()}/budget`, "PUT",
    {budget: toCents($("#bdg_amt").value)});
  await getLedgers(true);   // 强刷缓存：不刷则 accLoad 仍读到旧预算,进度区不更新
  bdgDirty = false;   // 已保存成最新值：回到跟随模式（他端后续改动/切账本可回填）
  msg("预算已保存 ✅"); accLoad();
}
/* 添加卡两态：点虚线卡原位展开输入（Enter 提交），添加/取消后收回 */
function accAddOpen(){
  $("#accAddCard").classList.add("on");
  $("#ac_name").focus();
}
function accAddClose(){
  $("#accAddCard").classList.remove("on");
  $("#ac_name").value = "";
}
async function addAccount(){
  if(!$("#ac_name").value)return msg("请输入账户名",false);
  await apiSend(`/api/accounts?ledger=${lid()}`, "POST", {name:$("#ac_name").value});
  accAddClose();msg("账户已添加 ✅");accLoad();loadAccs();   // accAddClose 顺手清空输入框
}
async function delAcc(id){
  const a = accRows.find(x => x.id === id) || {};
  const name = a.name || "该账户";   // 极端情况（列表未拉到）兜底
  const n = a.tx_count || 0;
  const tip = n > 0
    ? `删除账户「${name}」？其 ${n} 笔历史流水将变为「未指定账户」——分类和统计不变，也不会重新进入待确认。注意：之后重建同名账户不会自动关联回这些流水。`
    : `删除账户「${name}」？该账户下没有关联流水。`;
  if(!await uiConfirm(tip, "删除")) return;
  await api(`/api/accounts/${id}`,{method:"DELETE"});accLoad();loadAccs();
}
