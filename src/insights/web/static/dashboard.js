const LINE_COLOUR = "#1f5f8b";
const ANOMALY_COLOUR = "#b00020";

function anomalyPoints(series) {
  const points = series.counts.map(() => null);
  for (const anomaly of series.anomalies) {
    points[anomaly.index] = anomaly.count;
  }
  return points;
}

function drawSeries(series) {
  const canvas = document.getElementById(series.canvas_id);
  new Chart(canvas, {
    type: "line",
    data: {
      labels: series.labels,
      datasets: [
        {
          label: "Errors per hour",
          data: series.counts,
          borderColor: LINE_COLOUR,
          backgroundColor: LINE_COLOUR,
          borderWidth: 1.5,
          pointRadius: 0,
          pointStyle: "line",
        },
        {
          label: "Anomaly",
          data: anomalyPoints(series),
          showLine: false,
          borderColor: ANOMALY_COLOUR,
          backgroundColor: ANOMALY_COLOUR,
          pointStyle: "triangle",
          pointRadius: 7,
          pointHoverRadius: 9,
        },
      ],
    },
    options: {
      animation: false,
      maintainAspectRatio: false,
      interaction: { mode: "index", intersect: false },
      scales: {
        x: { ticks: { maxTicksLimit: 8 } },
        y: { beginAtZero: true, title: { display: true, text: "Errors" } },
      },
      plugins: { legend: { labels: { usePointStyle: true } } },
    },
  });
}

document.addEventListener("DOMContentLoaded", () => {
  const data = document.getElementById("series-data");
  if (data === null || typeof Chart === "undefined") {
    return;
  }
  JSON.parse(data.textContent).forEach(drawSeries);
});
