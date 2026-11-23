"use client";

/*
 * Temperature and humidity over time, drawn as inline SVG.
 *
 * No charting library: two series on one time axis is a few lines of path
 * maths, and the dependency would be larger than the whole rest of the bundle.
 * The y-axis is scaled to the data's own range (with a small pad) rather than
 * 0-100, because a room's temperature only ever moves a few degrees and a
 * zero-based axis would render it as a flat line.
 */

import { useEffect, useMemo, useState } from "react";

import { telemetryHistory } from "@/lib/api";
import type { TelemetryPoint } from "@/lib/types";
import { Card, CardTitle, Chip, Spinner } from "./ui";

const W = 760;
const H = 220;
const PAD = { top: 16, right: 16, bottom: 26, left: 40 };

type Series = { key: "temperature_c" | "humidity_pct"; label: string; color: string };

const SERIES: Series[] = [
  { key: "temperature_c", label: "Nhiệt độ (°C)", color: "var(--color-purple)" },
  { key: "humidity_pct", label: "Độ ẩm (%)", color: "var(--color-pink)" },
];

const RANGES = [
  { hours: 1, label: "1 giờ" },
  { hours: 6, label: "6 giờ" },
  { hours: 24, label: "24 giờ" },
];

function path(
  points: TelemetryPoint[],
  key: Series["key"],
  x: (ts: number) => number,
  y: (v: number) => number,
): string {
  let d = "";
  let open = false;
  for (const p of points) {
    const v = p[key];
    if (v == null || !Number.isFinite(v)) {
      // A gap in the data is drawn as a gap, not bridged over: a missing
      // sample means the node did not report, which is worth seeing.
      open = false;
      continue;
    }
    d += `${open ? "L" : "M"}${x(p.ts).toFixed(1)},${y(v).toFixed(1)} `;
    open = true;
  }
  return d.trim();
}

export function TelemetryChart({ tick }: { tick: number }) {
  const [hours, setHours] = useState(6);
  const [points, setPoints] = useState<TelemetryPoint[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    telemetryHistory(hours, 600)
      .then((r) => {
        if (!cancelled) {
          setPoints(r.points.slice().sort((a, b) => a.ts - b.ts));
          setError(null);
        }
      })
      .catch((e) => !cancelled && setError(e.message));
    return () => {
      cancelled = true;
    };
    // `tick` advances on every telemetry frame, so the chart follows the feed
    // instead of polling on its own schedule.
  }, [hours, tick]);

  const geometry = useMemo(() => {
    if (!points || points.length === 0) return null;
    const values = points.flatMap((p) =>
      [p.temperature_c, p.humidity_pct].filter((v): v is number => v != null && Number.isFinite(v)),
    );
    if (values.length === 0) return null;

    const t0 = points[0].ts;
    const t1 = points[points.length - 1].ts;
    const lo = Math.min(...values);
    const hi = Math.max(...values);
    const pad = Math.max((hi - lo) * 0.12, 1);
    const yLo = Math.max(0, lo - pad);
    const yHi = hi + pad;

    const x = (ts: number) =>
      PAD.left + ((ts - t0) / Math.max(t1 - t0, 1)) * (W - PAD.left - PAD.right);
    const y = (v: number) =>
      H - PAD.bottom - ((v - yLo) / Math.max(yHi - yLo, 1)) * (H - PAD.top - PAD.bottom);

    const ticks = [yLo, (yLo + yHi) / 2, yHi];
    return { x, y, yLo, yHi, ticks, t0, t1 };
  }, [points]);

  const time = (ts: number) =>
    new Date(ts).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });

  return (
    <Card>
      <CardTitle
        eyebrow="Lịch sử"
        title="Nhiệt độ & độ ẩm"
        aside={
          <div className="flex gap-1.5">
            {RANGES.map((r) => (
              <button
                key={r.hours}
                onClick={() => setHours(r.hours)}
                className={`h-8 rounded-pill px-3 text-xs font-medium transition-colors ${
                  hours === r.hours
                    ? "bg-purple text-white"
                    : "bg-ink/8 text-ink/60 hover:bg-ink/12"
                }`}
              >
                {r.label}
              </button>
            ))}
          </div>
        }
      />

      {error ? (
        <p className="py-10 text-center text-sm text-pink">{error}</p>
      ) : points === null ? (
        <p className="flex items-center justify-center gap-2 py-10 text-sm text-ink/40">
          <Spinner /> đang tải
        </p>
      ) : !geometry ? (
        <p className="py-10 text-center text-sm text-ink/40">
          Chưa có số liệu trong {hours} giờ qua. Hãy chạy thiết bị hoặc bộ mô phỏng.
        </p>
      ) : (
        <>
          <svg
            viewBox={`0 0 ${W} ${H}`}
            className="w-full"
            role="img"
            aria-label={`Biểu đồ nhiệt độ và độ ẩm ${hours} giờ qua`}
          >
            {geometry.ticks.map((v) => (
              <g key={v}>
                <line
                  x1={PAD.left}
                  x2={W - PAD.right}
                  y1={geometry.y(v)}
                  y2={geometry.y(v)}
                  stroke="var(--color-ink)"
                  strokeOpacity="0.1"
                  strokeDasharray="3 5"
                />
                <text
                  x={PAD.left - 8}
                  y={geometry.y(v) + 4}
                  textAnchor="end"
                  className="nums"
                  fontSize="11"
                  fill="var(--color-ink)"
                  fillOpacity="0.4"
                >
                  {v.toFixed(0)}
                </text>
              </g>
            ))}

            {[geometry.t0, (geometry.t0 + geometry.t1) / 2, geometry.t1].map((ts, i) => (
              <text
                key={i}
                x={geometry.x(ts)}
                y={H - 8}
                textAnchor={i === 0 ? "start" : i === 2 ? "end" : "middle"}
                fontSize="11"
                fill="var(--color-ink)"
                fillOpacity="0.4"
              >
                {time(ts)}
              </text>
            ))}

            {SERIES.map((s) => (
              <path
                key={s.key}
                d={path(points, s.key, geometry.x, geometry.y)}
                fill="none"
                stroke={s.color}
                strokeWidth="2.5"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            ))}
          </svg>

          <div className="mt-3 flex flex-wrap items-center gap-4">
            {SERIES.map((s) => (
              <span key={s.key} className="flex items-center gap-2 text-xs text-ink/60">
                <span className="h-0.5 w-5 rounded-pill" style={{ background: s.color }} />
                {s.label}
              </span>
            ))}
            <Chip>{points.length} mẫu</Chip>
          </div>
        </>
      )}
    </Card>
  );
}
