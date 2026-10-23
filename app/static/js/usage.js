  const root = document.documentElement;
  const savedTheme = localStorage.getItem("od.theme");
  if (savedTheme === "light" || savedTheme === "dark") root.dataset.theme = savedTheme;

  const number = new Intl.NumberFormat();
  const rows = document.getElementById("rows");
  const total = document.getElementById("total");
  const stamp = document.getElementById("stamp");
  const message = document.getElementById("message");
  const refresh = document.getElementById("refresh");

  function cell(row, value, className) {
    const td = document.createElement("td");
    td.textContent = value;
    if (className) td.className = className;
    row.append(td);
  }

  async function loadCounts() {
    refresh.disabled = true;
    message.textContent = "";
    stamp.textContent = "Refreshing from MySQL…";
    try {
      const response = await fetch("/api/usage-counts", { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      const requests = data.requests || [];
      const count = requests.reduce((sum, item) => sum + Number(item.total_requests || 0), 0);
      total.textContent = number.format(count);
      rows.replaceChildren();
      if (!requests.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.className = "empty";
        td.colSpan = 5;
        td.textContent = "No provider requests have been recorded.";
        tr.append(td);
        rows.append(tr);
      } else {
        for (const item of requests) {
          const tr = document.createElement("tr");
          cell(tr, item.provider, "provider");
          cell(tr, item.request_name, "request");
          cell(tr, number.format(Number(item.total_requests || 0)), "count");
          cell(tr, number.format(Number(item.today_requests || 0)), "count");
          const date = item.last_request ? new Date(`${String(item.last_request).replace(" ", "T")}Z`) : null;
          cell(tr, date && !Number.isNaN(date.valueOf()) ? date.toLocaleString() : "—", "last");
          rows.append(tr);
        }
      }
      stamp.textContent = `Updated ${new Date().toLocaleString()}`;
    } catch (error) {
      message.textContent = `Could not load request counts: ${error.message}`;
      stamp.textContent = "Database unavailable";
      rows.replaceChildren();
      total.textContent = "--";
    } finally {
      refresh.disabled = false;
    }
  }

  refresh.addEventListener("click", loadCounts);
  loadCounts();
