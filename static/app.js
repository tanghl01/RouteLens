"use strict";
const $ = id => document.getElementById(id);
const put = (id, value) => { $(id).textContent = value; };
const examples = {
  code: "用 Python 写一个函数，去掉列表里的重复元素，保留原来的顺序。",
  pii: "请将测试结果发给 qa@example.com，抄送 ops@example.org，并提醒 qa@example.com 查收。",
  long: "整理以下验收记录，归纳重复出现的问题。\n" +
        Array.from({length: 19}, (_, i) => "记录 " + (i + 1) + "：核对任务状态，断开网络后恢复连接，确认下载入口是否可用。").join("\n")
};
const state = {mode: "auto", scope: "narrow", tab: "matrix", expanded: false};
let seq = 0, timer;
const fmt = id => id ? id.replace(/-instruct$/, "").replaceAll("-", " ")
    .replace(/^qwen/, "Qwen").replace("coder","Coder").replace(/b$/, "B") : "已拦截";
function buttons(id, key) {
  for (const item of $(id).children) {
    item.setAttribute("aria-pressed", String((item.dataset.val || item.dataset.kind) === key));
  }
}
function tab(key) {
  state.tab = key;
  buttons("tabs", key);
  for (const name of ["matrix","mask","payload"]) $(name).hidden = name !== key;
}
function show(data) {
  $("err").hidden = true;
  $("result").hidden = $("detail").hidden = false;
  const a = data.web, b = data.api, total = a.rows.length;
  put("client", {responses:"Responses", messages:"Messages", chat:"Chat Completions"}[$("protocol").value]);
  put("tag", data.task + "任务　·　" + total + " 个本地模型");
  for (const side of ["web", "api"]) {
    const {selected, count, reason} = data[side];
    put(side+"count", total+" 个模型　→　"+count+" 个候选");
    put(side+"model", fmt(selected));
    put(side+"reason", reason);
  }
  const same = a.selected === b.selected;
  put("verdict", !b.selected ? "请求停止，未生成转发报文" : same ? "两端选中了同一个模型" : "差异来自令牌授权范围");
  let note = "两端都允许这个模型。对同一输入，排序结果一致。";
  if (!b.selected) note = state.mode === "fixed" ? "程序令牌未放行指定模型，不能静默切换到其他模型。" : "令牌没有可用模型，需要先核对授权。";
  else if (!same) note = "程序端无法选择 " + fmt(a.selected) + "。先查授权，再查排序规则。";
  else if ($("degraded").checked && state.mode !== "fixed") note = "连续限流降低了编程模型的优先级。取消勾选可对照正常结果。";
  else if (state.mode === "private") note = "保密模式只允许本机候选。此处所有模型均为本地示例。";
  put("explain", note);
  put("change",state.scope === "team" ? "切回单模型" : "模拟放行 3 个");
  $("rows").replaceChildren();
  const pairs = a.rows.map((left,i) => [left,b.rows[i]]);
  const score = pair => pair.some(x => x.state === "选中") ? 0 : pair[1].state === "候选" ? 1 : 2;
  pairs.sort((p,q)=>score(p)-score(q));
  for (const [left,right] of pairs.slice(0, state.expanded ? total : 4)) {
    const tr = $("rows").insertRow();
    tr.insertCell().textContent = fmt(left.id);
    tr.insertCell().textContent = left.task;
    for (const entry of [left,right]) {
      const span = document.createElement("span");
      span.className = entry.state === "选中" ? "chosen" : entry.state === "近期异常" ? "warn" : "";
      span.textContent = (entry.state === "选中" ? "✓ " : "") + entry.state;
      tr.insertCell().append(span);
    }
  }
  put("more",state.expanded ? "收起模型列表 ↑" : "查看全部 " + total + " 个模型 ↓");
  put("masked",data.masked);
  const n = Object.values(data.labels).reduce((a,b)=>a+b,0);
  put("masktip",n ? "替换了 "+n+" 个不同的联系方式。重复字段使用相同占位符。" : "示例规则没有匹配到手机号或邮箱。");
  put("from","脱敏后的请求 · " + data.path);
  put("native",JSON.stringify(data.inbound,null,2));
  put("output",data.outbound ? JSON.stringify(data.outbound,null,2) : "请求已拦截");
}
async function refresh() {
  clearTimeout(timer);
  const ticket = ++seq;
  for (const id of ["scope","mode"]) buttons(id,state[id]);
  const t = $("text").value;
  buttons("examples",Object.keys(examples).find(k=>examples[k] === t));
  $("pinned").hidden = state.mode !== "fixed";
  const options = {scope:state.scope, mode:state.mode, protocol:$("protocol").value, text:t,
                   degraded:$("degraded").checked, pinned:$("pinned").value};
  try {
    const response = await fetch("/compare", {method:"POST", headers:{"Content-Type":"application/json"},
                                             body:JSON.stringify(options)});
    const data = await response.json();
    if (ticket !== seq) return;
    if (!response.ok) throw new Error(data.error || "请检查输入格式。");
    show(data);
  } catch (e) {
    if (ticket !== seq) return;
    put("err", e instanceof TypeError ? "本地服务未连接，请检查 server.py。" : e.message);
    $("result").hidden = $("detail").hidden = true;
    $("err").hidden = false;
  }
}
function reset() {
  state.mode = "auto"; state.scope = "narrow"; state.expanded = false;
  $("text").value = examples.code; $("degraded").checked = false;
  $("protocol").selectedIndex = $("pinned").selectedIndex = 0;
  tab("matrix"); refresh();
}
for (const key of ["mode","scope","tabs","examples"]) {
  $(key).onclick = event => {
    const el = event.target.closest("button");
    if (!el) return;
    if (key === "tabs") return tab(el.dataset.val);
    if (key === "examples") {
      $("text").value = examples[el.dataset.kind];
      tab(el.dataset.kind === "pii" ? "mask" : "matrix");
    } else state[key] = el.dataset.val;
    refresh();
  };
}
$("text").oninput = () => { seq++; clearTimeout(timer); timer = setTimeout(refresh,200); };
$("protocol").onchange = () => { tab("payload"); refresh(); };
$("pinned").onchange = $("degraded").onchange = refresh;
$("more").onclick = () => { state.expanded = !state.expanded; refresh(); };
$("change").onclick = () => { state.scope = state.scope === "team" ? "narrow" : "team"; refresh(); };
$("open").onclick = () => $("guide").showModal();
$("run").onclick = () => { refresh(); if (innerWidth <= 810) $("run").scrollIntoView(); };
$("reset").onclick = reset;
reset();
