(() => {
  "use strict";

  const root = document.querySelector(".analytics-page");
  if (!root) return;

  const ranges = [...root.querySelectorAll("[data-analytics-range]")];
  const status = document.getElementById("analyticsHistoryStatus");
  const money = new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 2,
  });
  const dateFormat = new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
  let selectedRange = "1y";
  let requestNumber = 0;
  let historyController = null;

  function setState(id, message, detail = "") {
    const node = document.getElementById(id);
    const wrap = document.getElementById(id.replace("State", "ChartWrap"));
    if (!node) return;
    node.hidden = false;
    node.replaceChildren();
    const heading = document.createElement("strong");
    heading.textContent = message;
    node.append(heading);
    if (detail) {
      const paragraph = document.createElement("p");
      paragraph.className = "subtle";
      paragraph.textContent = detail;
      node.append(paragraph);
    }
    if (wrap) wrap.hidden = true;
  }

  function addSvg(plot, name, attrs = {}, parent = plot) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const [key, value] of Object.entries(attrs)) {
      node.setAttribute(key, String(value));
    }
    parent.append(node);
    return node;
  }

  function renderChart(prefix, rows, complete, stale) {
    const stateId = prefix + "State";
    const wrap = document.getElementById(prefix + "ChartWrap");
    const svg = document.getElementById(prefix + "Chart");
    const latest = document.getElementById(prefix + "Latest");
    const state = document.getElementById(stateId);
    if (!wrap || !svg || !state) return;

    if (!Array.isArray(rows) || rows.length === 0) {
      setState(
        stateId,
        "No collection snapshots in this range",
        "Daily history starts when snapshots are enabled. There is no historical collection valuation to display for this period yet."
      );
      if (latest) latest.textContent = "";
      return;
    }

    if (rows.length < 2) {
      setState(
        stateId,
        "One daily snapshot is available",
        "A second snapshot is needed before a value trend can be drawn. The first recorded value is " +
          money.format(Number(rows[0].value || 0)) + " on " + dateFormat.format(new Date(rows[0].date + "T12:00:00")) + "."
      );
      if (latest) latest.textContent = "Latest: " + money.format(Number(rows[0].value || 0));
      return;
    }

    state.hidden = true;
    wrap.hidden = false;
    if (latest) {
      const last = rows[rows.length - 1];
      latest.textContent = "Latest: " + money.format(Number(last.value || 0)) +
        " · " + dateFormat.format(new Date(last.date + "T12:00:00"));
    }

    wrap.querySelectorAll(".analytics-chart-warning").forEach(note => note.remove());
    const plot = svg.querySelector(".analytics-chart-plot");
    plot.replaceChildren();
    const width = 900;
    const height = 300;
    const margin = { top: 18, right: 24, bottom: 48, left: 90 };
    const x0 = margin.left;
    const x1 = width - margin.right;
    const y0 = margin.top;
    const y1 = height - margin.bottom;
    const values = rows.map(point => Number(point.value || 0));
    let min = Math.min(...values);
    let max = Math.max(...values);
    if (!Number.isFinite(min) || !Number.isFinite(max)) {
      setState(stateId, "Snapshot data could not be plotted", "A stored value was not a valid number.");
      return;
    }
    if (min === max) {
      const padding = Math.max(Math.abs(max) * 0.05, 1);
      min -= padding;
      max += padding;
    } else {
      const padding = (max - min) * 0.08;
      min -= padding;
      max += padding;
    }

    const times = rows.map(point => Date.parse(point.date + "T12:00:00Z"));
    const firstTime = times[0];
    const lastTime = times[times.length - 1];
    const x = time => x0 + ((time - firstTime) / Math.max(1, lastTime - firstTime)) * (x1 - x0);
    const y = value => y1 - ((value - min) / (max - min)) * (y1 - y0);

    for (let tick = 0; tick <= 4; tick += 1) {
      const value = min + ((max - min) * tick) / 4;
      const yy = y(value);
      addSvg(plot, "line", { x1: x0, y1: yy, x2: x1, y2: yy, class: "analytics-chart-gridline" });
      const label = addSvg(plot, "text", { x: x0 - 12, y: yy + 4, "text-anchor": "end", class: "analytics-chart-axis-label" });
      label.textContent = money.format(value);
    }

    const xTicks = Math.min(5, rows.length);
    for (let tick = 0; tick < xTicks; tick += 1) {
      const index = Math.round((rows.length - 1) * tick / Math.max(1, xTicks - 1));
      const point = rows[index];
      const xx = x(times[index]);
      addSvg(plot, "line", { x1: xx, y1: y0, x2: xx, y2: y1, class: "analytics-chart-gridline analytics-chart-gridline-vertical" });
      const label = addSvg(plot, "text", { x: xx, y: y1 + 25, "text-anchor": "middle", class: "analytics-chart-axis-label" });
      label.textContent = dateFormat.format(new Date(point.date + "T12:00:00"));
    }

    let path = "";
    rows.forEach((point, index) => {
      const command = index === 0 ? "M" : "L";
      path += command + x(times[index]).toFixed(2) + " " + y(values[index]).toFixed(2) + " ";
    });
    addSvg(plot, "path", { d: path.trim(), class: "analytics-chart-line" });

    rows.forEach((point, index) => {
      const circle = addSvg(plot, "circle", {
        cx: x(times[index]),
        cy: y(values[index]),
        r: rows.length > 120 ? 2.5 : 4,
        class: "analytics-chart-point",
        tabindex: "0",
        role: "img",
        "aria-label": dateFormat.format(new Date(point.date + "T12:00:00")) + ": " + money.format(values[index]),
      });
      const title = addSvg(circle, "title", {}, circle);
      title.textContent = dateFormat.format(new Date(point.date + "T12:00:00")) +
        " — " + money.format(values[index]) +
        " — " + Number(point.cards || 0).toLocaleString() + " cards";
    });

    const description = svg.querySelector("desc");
    if (description) {
      description.textContent = rows.length + " daily snapshots from " +
        rows[0].date + " through " + rows[rows.length - 1].date +
        ". Values are captured collection totals.";
    }
    if (!complete) {
      const note = document.createElement("p");
      note.className = "analytics-chart-warning";
      note.textContent = "Some daily snapshots are missing in this range. The chart connects recorded dates only; missing days are not estimated.";
      wrap.append(note);
    }
    if (stale) {
      const note = document.createElement("p");
      note.className = "analytics-chart-warning";
      note.textContent = "The latest available snapshot is more than 48 hours old. This chart may not reflect recent collection changes.";
      wrap.append(note);
    }
  }

  function updateRangeButtons() {
    for (const button of ranges) {
      const active = button.dataset.analyticsRange === selectedRange;
      button.setAttribute("aria-pressed", active ? "true" : "false");
      button.classList.toggle("is-active", active);
    }
  }

  async function loadHistory(range) {
    selectedRange = range;
    updateRangeButtons();
    if (historyController) historyController.abort();
    historyController = new AbortController();
    const thisRequest = ++requestNumber;
    if (status) status.textContent = "Loading " + range.toUpperCase() + " collection history…";
    setState("analyticsCombinedState", "Loading historical snapshots…");
    setState("analyticsPersonalState", "Loading your collection history…");

    try {
      const response = await fetch("/api/analytics/history?range=" + encodeURIComponent(range), {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Accept": "application/json" },
        signal: historyController.signal,
      });
      const payload = await response.json();
      if (thisRequest !== requestNumber) return;

      if (!response.ok || !payload.available) {
        const message = payload.message || "Historical snapshots are not available from the current database configuration.";
        setState("analyticsCombinedState", "Collection history is unavailable", message);
        setState("analyticsPersonalState", "Your collection history is unavailable", message);
        if (status) status.textContent = "Current totals are available above. " + message;
        return;
      }

      renderChart("analyticsCombined", payload.combined, payload.combined_complete, payload.stale);
      if (payload.personal_available) {
        renderChart("analyticsPersonal", payload.personal, payload.personal_complete, payload.stale);
      } else {
        setState(
          "analyticsPersonalState",
          "No collection is linked to this account",
          "A personal history can be shown only for the collection owned by the signed-in account."
        );
      }

      const warnings = [];
      if (payload.stale) warnings.push("The latest snapshot is more than 48 hours old.");
      if (!payload.combined_complete || (payload.personal_available && payload.personal.length && !payload.personal_complete)) {
        warnings.push("Some daily snapshots are missing in this range.");
      }
      if (!payload.combined.length) warnings.push("No historical snapshots have been recorded yet.");
      if (status) status.textContent = warnings.length ? warnings.join(" ") : "Daily snapshot history is up to date for this range.";
    } catch (error) {
      if (thisRequest !== requestNumber || error?.name === "AbortError") return;
      setState(
        "analyticsCombinedState",
        "Could not load collection history",
        "The history service could not be reached. Current collection totals remain available above."
      );
      setState(
        "analyticsPersonalState",
        "Could not load your collection history",
        "The history service could not be reached. Your current collection total remains available above."
      );
      if (status) status.textContent = "Collection history could not be loaded. Please try again later.";
    }
  }

  for (const button of ranges) {
    button.addEventListener("click", () => loadHistory(button.dataset.analyticsRange));
  }
  loadHistory(selectedRange);
})();
