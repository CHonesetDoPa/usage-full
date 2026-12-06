/* usage-details dashboard plugin — /usagedetails as a panel.
 * Same numbers as the Telegram report: every aggregate is served by plugin_api.py, which
 * imports the report module wholesale. This file only formats and lays out.
 */
(function () {
  "use strict";

  var SDK = window.__HERMES_PLUGIN_SDK__;
  var registry = window.__HERMES_PLUGINS__;
  if (!SDK || !registry) return;

  var React = SDK.React;
  var h = React.createElement;
  var useState = SDK.hooks.useState;
  var useEffect = SDK.hooks.useEffect;
  var useCallback = SDK.hooks.useCallback;
  var useMemo = SDK.hooks.useMemo;

  var API = "/api/plugins/usage-full";
  var NAME = "usage-full";

  var WINDOWS = [
    { key: "today", label: "今天" },
    { key: "7d", label: "7 天" },
    { key: "30d", label: "30 天" },
    { key: "all", label: "全部" }
  ];

  var THEMES = [
    { key: "dark", label: "暗色" },
    { key: "light", label: "亮色" }
  ];
  // 竖版信息密度最高；16:10 适合投到宽屏/群里横向看
  var ASPECTS = [
    { key: "tall", label: "竖版" },
    { key: "16:10", label: "宽屏" }
  ];

  // ---- formatting ---------------------------------------------------------

  function int(v) {
    return (v === null || v === undefined ? 0 : Math.round(v)).toLocaleString("en-US");
  }

  function compact(v) {
    var x = Number(v) || 0;
    if (x >= 1e9) return (x / 1e9).toFixed(1) + "B";
    if (x >= 1e6) return (x / 1e6).toFixed(1) + "M";
    if (x >= 1e4) return Math.round(x / 1e3) + "k";
    if (x >= 1e3) return (x / 1e3).toFixed(1) + "k";
    return int(x);
  }

  function pct(v, digits) {
    if (v === null || v === undefined) return "—";
    var x = Number(v) || 0;
    return x.toFixed(digits === undefined ? 1 : digits) + "%";
  }

  function cls() {
    return Array.prototype.slice.call(arguments).filter(Boolean).join(" ");
  }

  // ---- small building blocks ---------------------------------------------

  function Panel(props) {
    return h("section", { className: cls("ud-panel", props.wide && "ud-span2", props.className) },
      h("header", { className: "ud-panel-head" },
        h("h2", null, props.title),
        props.hint ? h("span", { className: "ud-hint" }, props.hint) : null,
        props.right || null),
      h("div", { className: "ud-panel-body" }, props.children));
  }

  function Stat(props) {
    return h("div", { className: cls("ud-stat", props.primary && "ud-stat-primary"), title: props.title || "" },
      h("div", { className: "ud-stat-label" }, props.label),
      h("div", { className: "ud-stat-value" }, props.value),
      props.hint ? h("div", { className: "ud-stat-hint" }, props.hint) : null);
  }

  function BarRow(props) {
    var p = Math.max(0, Math.min(100, Number(props.share) || 0));
    return h("div", { className: "ud-bar-row", title: props.title || "" },
      h("div", { className: "ud-bar-name" }, props.name),
      h("div", { className: "ud-bar-track" },
        h("div", { className: "ud-bar-fill", style: { width: p + "%" } })),
      h("div", { className: "ud-bar-value" }, props.value),
      h("div", { className: "ud-bar-meta" }, props.meta || ""));
  }

  function Table(props) {
    return h("div", { className: "ud-table-wrap" },
      h("table", { className: "ud-table" },
        h("thead", null, h("tr", null,
          props.columns.map(function (c, i) {
            return h("th", { key: i, className: cls(c.right && "ud-right", c.hideSm && "ud-hide-sm") },
              c.label);
          }))),
        h("tbody", null, props.rows.map(function (row, ri) {
          return h("tr", { key: ri }, props.columns.map(function (c, ci) {
            return h("td", { key: ci, className: cls(c.right && "ud-right", c.hideSm && "ud-hide-sm") },
              c.render ? c.render(row) : row[c.key]);
          }));
        }))));
  }

  // ---- main page ---------------------------------------------------------

  function UsageDetailsPage() {
    var win = useState("today");
    var windowKey = win[0], setWindowKey = win[1];
    var dataState = useState(null);
    var data = dataState[0], setData = dataState[1];
    var errState = useState("");
    var error = errState[0], setError = errState[1];
    var busyState = useState(false);
    var busy = busyState[0], setBusy = busyState[1];
    var imgState = useState("");
    var imgUrl = imgState[0], setImgUrl = imgState[1];
    var imgBusyState = useState(false);
    var imgBusy = imgBusyState[0], setImgBusy = imgBusyState[1];
    // 出图设置：服务端 /image 支持 theme/aspect，前端把选择透传过去
    var imgThemeState = useState("dark");
    var imgTheme = imgThemeState[0], setImgTheme = imgThemeState[1];
    var imgAspectState = useState("tall");
    var imgAspect = imgAspectState[0], setImgAspect = imgAspectState[1];
    // 「来源 × 类别 / 按类别」切换（默认来源 × 类别：比单看类别细一档）
    var splitModeState = useState("src");
    var splitMode = splitModeState[0], setSplitMode = splitModeState[1];
    var menuState = useState(false);
    var menuOpen = menuState[0], setMenuOpen = menuState[1];

    var load = useCallback(function (key) {
      setBusy(true);
      setError("");
      return SDK.fetchJSON(API + "/report?window=" + encodeURIComponent(key) + "&limit=8")
        .then(function (payload) {
          setData(payload);
          setBusy(false);
        })
        .catch(function (e) {
          setError(String(e && e.message ? e.message : e));
          setBusy(false);
        });
    }, []);

    useEffect(function () { load(windowKey); }, [windowKey, load]);

    // 初次拿到报表时对齐「上次选过的出图设置」（/usagedetails 用的是同一份记忆）
    useEffect(function () {
      if (!data || !data.settings) return;
      if (data.settings.theme) setImgTheme(data.settings.theme);
      if (data.settings.aspect) setImgAspect(data.settings.aspect);
    }, [data]);

    // PNG report: fetched with the host's auth helper, then shown as a blob URL.
    useEffect(function () {
      if (!imgUrl) return;
      return function () { URL.revokeObjectURL(imgUrl); };
    }, [imgUrl]);

    // themeArg/aspectArg 让「刚点的那个选项」立刻生效，不用等 state 更新完再点第二次
    var showImage = function (themeArg, aspectArg) {
      if (imgBusy) return;
      var useTheme = themeArg || imgTheme;
      var useAspect = aspectArg || imgAspect;
      setImgBusy(true);
      setError("");
      var qs = "/image?window=" + encodeURIComponent(windowKey) +
        "&theme=" + encodeURIComponent(useTheme) +
        "&aspect=" + encodeURIComponent(useAspect);
      SDK.authedFetch(API + qs)
        .then(function (res) {
          if (!res.ok) throw new Error("HTTP " + res.status);
          return res.blob();
        })
        .then(function (blob) {
          setImgUrl(function (old) {
            if (old) URL.revokeObjectURL(old);
            return URL.createObjectURL(blob);
          });
          setImgBusy(false);
          setMenuOpen(false);
          setTimeout(function () {
            var shot = document.querySelector(".ud-shot");
            if (shot && shot.scrollIntoView) shot.scrollIntoView({ block: "nearest", behavior: "smooth" });
          }, 60);
        })
        .catch(function (e) {
          setError("出图失败：" + String(e && e.message ? e.message : e));
          setImgBusy(false);
        });
    };

    var trendMax = useMemo(function () {
      if (!data || !data.trend || !data.trend.length) return 1;
      return Math.max.apply(null, data.trend.map(function (d) { return d.total || 0; }).concat([1]));
    }, [data]);

    var hourMax = useMemo(function () {
      if (!data || !data.hours || !data.hours.length) return 1;
      return Math.max.apply(null, data.hours.map(function (d) { return d.total || 0; }).concat([1]));
    }, [data]);

    var header = h("div", { className: "ud-hero" },
      h("div", { className: "ud-hero-main" },
        h("div", { className: "ud-kicker" }, "Token 用量"),
        h("h1", null, "🐾 Token 用量"),
        h("p", null,
          data ? data.window.label + " · " + data.window.span + " · GMT+8 · 生成于 " + data.generated_at
               : "正在翻账本…")),
      h("div", { className: "ud-controls" },
        h("div", { className: "ud-pills" }, WINDOWS.map(function (w) {
          return h("button", {
            key: w.key,
            className: cls("ud-pill", windowKey === w.key && "active"),
            onClick: function () { setWindowKey(w.key); }
          }, w.label);
        })),
        h("button", { className: "ud-btn", onClick: function () { load(windowKey); }, disabled: busy },
          busy ? "刷新中…" : "刷新"),
        // 出图 + 出图设置合成一个按钮：点开是二级菜单，选配色/版式，再点「生成图片」
        h("div", { className: "ud-menu" },
          h("button", {
            className: cls("ud-btn", menuOpen && "active"),
            onClick: function () { setMenuOpen(function (v) { return !v; }); },
            disabled: imgBusy,
            title: "出图设置"
          }, imgBusy ? "出图中…" : "出图 ▾"),
          menuOpen ? h("div", {
            className: "ud-menu-backdrop",
            onClick: function () { setMenuOpen(false); }
          }) : null,
          menuOpen ? h("div", { className: "ud-menu-panel" },
            h("div", { className: "ud-menu-label" }, "配色"),
            h("div", { className: "ud-menu-row" }, THEMES.map(function (t) {
              return h("button", {
                key: t.key,
                className: cls("ud-pill", imgTheme === t.key && "active"),
                onClick: function () { setImgTheme(t.key); }
              }, t.label);
            })),
            h("div", { className: "ud-menu-label" }, "版式"),
            h("div", { className: "ud-menu-row" }, ASPECTS.map(function (a) {
              return h("button", {
                key: a.key,
                className: cls("ud-pill", imgAspect === a.key && "active"),
                onClick: function () { setImgAspect(a.key); }
              }, a.label);
            })),
            h("button", {
              className: "ud-btn ud-menu-go",
              onClick: function () { setMenuOpen(false); showImage(); }
            }, "生成图片")) : null)));

    if (error) {
      return h("div", { className: "ud-page" }, header,
        h("div", { className: "ud-error" }, error));
    }
    if (!data) {
      return h("div", { className: "ud-page" }, header,
        h("div", { className: "ud-loading" }, "读取中…"));
    }

    var t = data.totals || {};
    var s = data.structure || {};

    var statCards = h("div", { className: "ud-stats" },
      h(Stat, {
        label: "总 tokens", primary: true, value: compact(t.burn),
        hint: "prompt " + compact(t.prompt) + " + 输出 " + compact(t.output), title: int(t.burn)
      }),
      h(Stat, {
        label: "非缓存（入+出）", value: compact(t.billed),
        hint: "缓存读另计 " + compact(t.cache_read), title: int(t.billed)
      }),
      h(Stat, { label: "调用", value: int(t.calls), hint: "平均 " + compact(s.avg_per_call) + " / 次" }),
      h(Stat, { label: "缓存占总量", value: pct(s.cache_share), hint: "命中率 " + pct(s.hit_rate) }),
      h(Stat, { label: "输出占比", value: pct(s.output_share), hint: "推理/输出 " + pct(s.reasoning_over_output) }),
      h(Stat, {
        label: "最重时段", value: (s.peak_hour === undefined ? "—" : String(s.peak_hour).padStart(2, "0") + ":00"),
        hint: s.peak_hour_total ? compact(s.peak_hour_total) + " · " + int(s.peak_hour_calls) + " 次" : ""
      }));

    var profiles = (data.profiles || []).map(function (p) {
      return h(BarRow, {
        key: "p-" + p.name, name: p.name, share: p.share, value: pct(p.share),
        meta: compact(p.total) + " · " + int(p.calls) + " 次 · 命中 " + pct(p.hit, 0)
      });
    });

    var cats = (data.categories || []).map(function (c) {
      return h(BarRow, {
        key: "c-" + c.name, name: c.name, share: c.share, value: pct(c.share),
        meta: compact(c.total) + " · " + int(c.calls) + " 次 · 均 " + int(c.avg) + " · 命中 " + pct(c.hit, 0)
      });
    });

    var srcCatRows = (data.sources || []).map(function (x) {
      return { name: x.name, calls: int(x.calls), tokens: int(x.tokens), share: pct(x.share) };
    });

    var modelRows = (data.models || []).map(function (m) {
      return { name: m.name, total: m.total, share: pct(m.share), calls: int(m.calls), hit: pct(m.hit, 0) };
    });

    var hourBars = h("div", { className: "ud-bars" }, (data.hours || []).map(function (b) {
      var p = Math.max(1.5, (b.total / hourMax) * 100);
      return h("div", {
        key: "h-" + b.hour,
        className: "ud-bar-col",
        title: String(b.hour).padStart(2, "0") + ":00 · " + int(b.total) + " tokens · " + int(b.calls) + " 次"
      },
        h("div", { className: "ud-bar-col-fill", style: { height: p + "%" } }),
        h("div", { className: "ud-bar-col-label" }, String(b.hour).padStart(2, "0")));
    }));

    var trendBars = h("div", { className: "ud-bars" }, (data.trend || []).map(function (b) {
      var p = Math.max(1.5, (b.total / trendMax) * 100);
      return h("div", {
        key: "t-" + b.date, className: "ud-bar-col",
        title: b.date + " · " + int(b.total) + " tokens"
      },
        h("div", { className: "ud-bar-col-fill", style: { height: p + "%" } }),
        h("div", { className: "ud-bar-col-label" }, b.date.slice(5)));
    }));

    var cache = data.cache || {};
    var cacheLines = h("div", { className: "ud-kv" },
      h("div", null, h("span", null, "整体命中"), h("b", null, pct(cache.overall_hit))),
      h("div", null, h("span", null, "命中读 / 总 prompt"),
        h("b", null, compact(cache.cache_read) + " / " + compact(cache.prompt_total))),
      h("div", null, h("span", null, "读 / 未命中 / 写"),
        h("b", null, pct(s.cache_share) + " / " + pct(s.input_share) + " / " + pct(s.output_share))),
      h("div", null, h("span", null, "长会话(≥20 次)"),
        h("b", null, cache.long_hit === null || cache.long_hit === undefined
          ? "—" : pct(cache.long_hit) + " · 未命中占 " + pct(cache.long_miss_share))));

    var miss = (data.miss_attribution || []).map(function (m) {
      return h(BarRow, {
        key: "m-" + m.name, name: m.name, share: m.share, value: compact(m.miss),
        meta: "命中 " + pct(m.hit) + " · 占未命中 " + pct(m.share)
      });
    });

    // 缓存挽回复盘：命中率回答不了「还能不能省」，这四类事件才说明未命中摊在哪
    var probe = data.cache_probe || {};
    var probeLines = [];
    if (probe.miss_total) {
      var cold = probe.cold || {}, gap = probe.gap || {}, sw = probe.switch || {}, cp = probe.compact || {};
      probeLines.push(["冷启动", compact(cold.miss) + " tok · 占未命中 " + pct(cold.share) +
        "（" + int(cold.rows) + " 行 / " + int(cold.calls) + " 次调用，缓存读为 0）"]);
      probeLines.push(["中断后", int(gap.sessions) + " / " + int(probe.sessions) + " 个会话隔过 30 分钟 · 未命中占 " +
        pct(gap.share)]);
      probeLines.push(["切模型", int(sw.sessions) + " 个会话中途换过模型 · 切换行未命中占 " + pct(sw.share) +
        (sw.miss ? "（" + compact(sw.miss) + " tok）" : "")]);
      probeLines.push(["压缩后", (cp.sessions ? int(cp.sessions) + " 个会话 · 主链路未命中占 " + pct(cp.miss_share) : "窗口内无压缩") +
        (cp.hit === null || cp.hit === undefined ? "" : " · 命中 " + pct(cp.hit) + " vs 干净 " + pct(cp.clean_hit))]);
    }
    var probePanel = probeLines.length ? h("div", null,
      h("h3", { className: "ud-sub" }, "挽回复盘"),
      h("div", { className: "ud-kv" }, probeLines.map(function (kv, i) {
        return h("div", { key: "cp-" + i }, h("span", null, kv[0]), h("b", null, kv[1]));
      }))) : null;

    var snap = data.session_stats || {};
    var snapshot = h("div", { className: "ud-kv" },
      h("div", null, h("span", null, "会话数"), h("b", null, int(snap.count))),
      h("div", null, h("span", null, "平均调用"), h("b", null, String(snap.avg_calls || 0))),
      h("div", null, h("span", null, "平均 tokens"), h("b", null, compact(snap.avg_tokens))),
      h("div", null, h("span", null, "峰值上下文"), h("b", null, compact(snap.peak_context))));

    var sessionRows = (data.sessions || []).map(function (x) {
      return {
        title: (x.profile && x.profile !== "default" ? x.profile + ":" : "") + (x.title || x.sid),
        total: int(x.total), calls: int(x.calls), task: x.task,
        hit: pct(x.hit, 0), span: x.first + " → " + x.last
      };
    });

    var tools = data.tools || { rows: [] };
    var toolRows = (tools.rows || []).map(function (x) {
      return { name: x.name, count: int(x.count), chars: int(x.chars),
               tok: x.tokens_est === undefined ? "—" : compact(x.tokens_est), share: pct(x.share) };
    });

    var skills = data.skills || { rows: [] };
    var skillRows = (skills.rows || []).map(function (x) {
      var tok = int(x.tok);
      var hasChars = int(x.chars) > 0;
      return {
        name: x.name, view: int(x.view), edit: int(x.edit), tok: tok,
        tokTxt: hasChars ? (tok >= 1000 ? (tok / 1000).toFixed(1) + "k" : String(tok)) : "—"
      };
    });

    var cum = data.cumulative || {};

    var sp = data.prompt || {};
    var ef = data.efficiency || {};
    var hc = data.health || {};
    var rev = data.review || {};
    var anom = data.anomaly || {};
    var attr = data.attribution || {};
    var effLines = [];
    if (sp.chars) {
      effLines.push(["常驻 prompt", "≈" + compact(sp.tokens_est) + " tok（" + int(sp.chars) + " 字符）" +
        (sp.window_delta ? " · 窗口内 " + int(sp.window_delta) + " 字符" : "") +
        " · 现役版用于 " + int(sp.sessions) + " 个会话"]);
    }
    if (ef.per_turn) {
      effLines.push(["单位产出", "每轮 " + compact(ef.per_turn) + " tok · 每小时 " + compact(ef.per_hour) +
        " · 每次工具调用 " + compact(ef.per_tool) + "（" + int(ef.turns) + " 轮 / " +
        int(ef.tool_calls) + " 次工具）"]);
    }
    if (hc.sessions) {
      effLines.push(["上下文健康", "p50 " + compact(hc.context_p50) + " · p90 " + compact(hc.context_p90) +
        " · ≥100k " + int(hc.big_sessions) + " 个（" + pct(hc.big_share, 0) + "）· 压缩 " +
        int(hc.compressions) + " 次 · rewind " + int(hc.rewinds) + (hc.advice ? " → " + hc.advice : "")]);
    }
    if (rev.calls) {
      effLines.push(["background_review", int(rev.calls) + " 次 · 占 " + pct(rev.share) +
        " · 均 " + compact(rev.per_call)]);
    }
    if (anom.days >= 5 && anom.applicable !== false) {
      effLines.push(["异常判据", "今日 = 近 " + anom.days + " 天 p90 的 " + (Number(anom.ratio) || 0).toFixed(2) +
        "×（p90 " + compact(anom.p90) + "）" + (anom.flag ? " · 异常偏高" : " · 正常")]);
    }
    if (attr.mode === "split" && Math.abs(Number(attr.diff) || 0) > 0) {
      effLines.push(["日内归属", "按小时分摊 " + compact(attr.spread_total) + " vs 整行归起始日 " +
        compact(attr.session_total) + "（差 " + compact(attr.diff) + "）"]);
    }
    var wastePanel = effLines.length ? h("div", { className: "ud-kv" }, effLines.map(function (kv, i) {
      return h("div", { key: "w-" + i }, h("span", null, kv[0]), h("b", null, kv[1]));
    })) : null;

    return h("div", { className: "ud-page" },
      header,
      statCards,
      h("div", { className: "ud-grid" },
        h(Panel, { title: "按 Profile", hint: "谁在烧" },
          profiles.length ? profiles : h("div", { className: "ud-empty" }, "窗口内无记录")),
        h(Panel, {
          title: splitMode === "src" ? "按来源 × 类别" : "按类别",
          hint: splitMode === "src" ? "谁在点火" : "在干什么",
          right: h("div", { className: "ud-pills" },
            h("button", {
              className: cls("ud-pill", splitMode === "src" && "active"),
              onClick: function () { setSplitMode("src"); }
            }, "来源 × 类别"),
            h("button", {
              className: cls("ud-pill", splitMode === "cat" && "active"),
              onClick: function () { setSplitMode("cat"); }
            }, "按类别"))
        },
          splitMode === "src"
            ? (srcCatRows.length ? h(Table, {
                columns: [
                  { label: "来源 × 类别", key: "name" },
                  { label: "调用", key: "calls", right: true },
                  { label: "tokens", key: "tokens", right: true }
                ],
                rows: srcCatRows
              }) : h("div", { className: "ud-empty" }, "窗口内无记录"))
            : (cats.length ? cats : h("div", { className: "ud-empty" }, "窗口内无记录"))),

        h(Panel, { title: "模型 / 通道", wide: true },
          h(Table, {
            columns: [
              { label: "模型", key: "name" },
              { label: "tokens", key: "total", right: true, render: function (r) { return int(r.total); } },
              { label: "占比", key: "share", right: true, hideSm: true },
              { label: "调用", key: "calls", right: true },
              { label: "命中", key: "hit", right: true, hideSm: true }
            ],
            rows: modelRows
          })),

        h(Panel, { title: "最烧的会话", wide: true },
          h(Table, {
            columns: [
              { label: "会话", key: "title" },
              { label: "tokens", key: "total", right: true },
              { label: "调用", key: "calls", right: true },
              { label: "类别", key: "task", hideSm: true },
              { label: "命中", key: "hit", right: true, hideSm: true },
              { label: "时间", key: "span", hideSm: true }
            ],
            rows: sessionRows
          })),

        h(Panel, { title: "近 7 天趋势", hint: "尾巴拖出来的热痕" }, trendBars),

        h(Panel, { title: "时段分布", hint: "GMT+8 · 每小时" }, hourBars),

        h(Panel, { title: "缓存命中拆解", hint: "越高越省" },
          h("div", null, cacheLines,
            h("h3", { className: "ud-sub" }, "未命中归因"),
            miss.length ? miss : h("div", { className: "ud-empty" }, "无"),
            probePanel)),

        h(Panel, { title: "会话画像", hint: "一口气烧多深" }, snapshot),

        skillRows.length ? h(Panel, {
          title: "技能调用频次",
          hint: int(skills.skills) + " 个技能 · 加载 " + int(skills.views) + " · 改动 " + int(skills.edits) +
            " · 体量 ≈" + (int(skills.tok) >= 1000 ? (int(skills.tok) / 1000).toFixed(1) + "k" : int(skills.tok)) + " tok"
        },
          h(Table, {
            columns: [
              { label: "技能", key: "name" },
              { label: "加载", key: "view", right: true },
              { label: "改动", key: "edit", right: true },
              { label: "体量", key: "tokTxt", right: true }
            ],
            rows: skillRows
          })) : null,

        toolRows.length ? h(Panel, {
          title: "工具结果体量", hint: "合计 " + int(tools.total_chars) + " 字符 ≈" +
            compact(tools.total_tokens_est) + " tok · tool 占 " + pct(tools.tool_share)
        },
          h(Table, {
            columns: [
              { label: "工具", key: "name" },
              { label: "条数", key: "count", right: true },
              { label: "字符", key: "chars", right: true },
              { label: "≈tok", key: "tok", right: true, hideSm: true },
              { label: "占比", key: "share", right: true, hideSm: true }
            ],
            rows: toolRows
          })) : null,


        wastePanel ? h(Panel, { title: "效率与健康", hint: "常驻 prompt · 单位产出 · 上下文压力", wide: true }, wastePanel) : null,
        imgUrl ? h(Panel, {
          title: "PNG 报表", wide: true,
          right: h("a", { className: "ud-link", href: imgUrl, download: "usage.png" }, "下载")
        }, h("img", { className: "ud-shot", src: imgUrl, alt: "usage report" })) : null
      ),
      h("footer", { className: "ud-footer" },
        h("div", { className: "ud-cum" },
          "累计至今：调用 " + int(cum.calls) + " 次 · 总 tokens " + compact(cum.total) + "（非缓存 " +
          compact(cum.billed) + "）· 缓存读 " +
          compact(cum.cache_read) + " · 推理 " + compact(cum.reasoning) + " · 覆盖 " + int(cum.days) + " 天"),
        h("div", { className: "ud-quip" }, data.quip || "")));
  }

  registry.register(NAME, UsageDetailsPage);
})();
