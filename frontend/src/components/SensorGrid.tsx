"use client";

/*
 * The four live readings. Each tile distinguishes three states that a naive
 * dashboard conflates: a real value, a value the gateway has never received,
 * and a value that has gone stale because the node stopped reporting.
 */

import { useEffect, useState } from "react";

import type { SensorReadings } from "@/lib/types";
import { Card, Chip, NoValue } from "./ui";

/** A reading older than this is shown as stale. The simulator publishes every
 *  few seconds and the firmware every 30s, so 90s means "two missed periods". */
const STALE_AFTER_MS = 90_000;

function Tile({
  label,
  unit,
  value,
  stale,
  children,
}: {
  label: string;
  unit?: string;
  value: number | null | undefined;
  stale: boolean;
  children?: React.ReactNode;
}) {
  const has = typeof value === "number" && Number.isFinite(value);
  return (
    <Card className="flex flex-col justify-between">
      <p className="eyebrow">{label}</p>
      <p className="mt-3 font-display text-4xl leading-none font-semibold text-ink nums">
        {has ? (
          <>
            {value}
            {unit ? <span className="ml-1 text-xl text-ink/40">{unit}</span> : null}
          </>
        ) : (
          <NoValue />
        )}
      </p>
      <div className="mt-4 flex min-h-7 items-center gap-2">
        {has && stale ? <Chip tone="alert">số liệu cũ</Chip> : children}
      </div>
    </Card>
  );
}

export function SensorGrid({
  readings,
  ts,
}: {
  readings: SensorReadings | null;
  ts: number | null;
}) {
  // Re-render on a timer so "stale" appears without waiting for a new frame.
  const [, tick] = useState(0);
  useEffect(() => {
    const id = setInterval(() => tick((n) => n + 1), 5000);
    return () => clearInterval(id);
  }, []);

  const age = ts ? Date.now() - ts : null;
  const stale = age !== null && age > STALE_AFTER_MS;

  const round = (n: number | null | undefined, places = 1) =>
    typeof n === "number" && Number.isFinite(n) ? Number(n.toFixed(places)) : null;

  return (
    <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
      <Tile label="Nhiệt độ" unit="°C" value={round(readings?.temperature_c)} stale={stale}>
        {typeof readings?.temperature_c === "number" ? (
          <Chip tone={readings.temperature_c > 30 ? "alert" : "live"} dot>
            {readings.temperature_c > 30 ? "nóng" : "ổn"}
          </Chip>
        ) : null}
      </Tile>

      <Tile label="Độ ẩm" unit="%" value={round(readings?.humidity_pct)} stale={stale} />

      <Tile
        label="Ánh sáng"
        value={round(readings?.light_lux_est ?? readings?.light_raw, 0)}
        unit={readings?.light_lux_est != null ? "lux" : undefined}
        stale={stale}
      >
        {readings?.light_lux_est == null && readings?.light_raw != null ? (
          <Chip>giá trị ADC thô</Chip>
        ) : null}
      </Tile>

      <Card className="flex flex-col justify-between">
        <p className="eyebrow">Chuyển động</p>
        <p className="mt-3 font-display text-4xl leading-none font-semibold text-ink">
          {readings?.motion == null ? <NoValue /> : readings.motion ? "Có" : "Không"}
        </p>
        <div className="mt-4 flex min-h-7 items-center gap-2">
          {readings?.motion ? (
            <Chip tone="select" dot>
              PIR đang kích hoạt
            </Chip>
          ) : readings?.motion === false ? (
            <Chip>phòng yên tĩnh</Chip>
          ) : null}
        </div>
      </Card>
    </div>
  );
}
