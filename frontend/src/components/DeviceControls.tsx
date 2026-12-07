"use client";

/*
 * Light, fan and LCD controls.
 *
 * The invariant that shapes this whole component: **a control reflects the
 * device, never the click.** Pressing "Bật" sends a command and shows it as
 * pending; the switch only moves when the device's own state message arrives
 * over MQTT and reaches us on the WebSocket. If the device never acks, the
 * pending state resolves into a visible warning rather than silently
 * succeeding. That is why there is no local `useState` for "is the light on".
 */

import { useEffect, useRef, useState } from "react";

import { setFan, setLcd, setLight } from "@/lib/api";
import type { CommandResponse, Device } from "@/lib/types";
import { Button, Card, CardTitle, Chip, Spinner } from "./ui";

/** The swatches.
 *
 * Each `hex` is what `ai/homepilot_ai/llm/colors.py` actually resolves that
 * Vietnamese name to -- verified against the parser, not guessed. They have to
 * match, or the swatch would preview one colour while the LED showed another
 * and the "currently selected" ring would never light. `xanh` alone is
 * deliberately absent: it means both blue and green in Vietnamese, and the
 * parser resolves it to blue, so the two are offered by their unambiguous
 * names instead. */
const COLORS: Array<{ name: string; label: string; hex: string }> = [
  { name: "trắng", label: "Trắng", hex: "#ffffff" },
  { name: "đỏ", label: "Đỏ", hex: "#ff0000" },
  { name: "xanh dương", label: "Xanh dương", hex: "#0000ff" },
  { name: "xanh da trời", label: "Xanh da trời", hex: "#78beff" },
  { name: "xanh lá", label: "Xanh lá", hex: "#00ff00" },
  { name: "vàng", label: "Vàng", hex: "#ffdc00" },
  { name: "cam", label: "Cam", hex: "#ff7800" },
  { name: "hồng", label: "Hồng", hex: "#ff3296" },
  { name: "tím", label: "Tím", hex: "#a000ff" },
  { name: "trắng ấm", label: "Trắng ấm", hex: "#ffaa5a" },
];

type Pending = { what: string; since: number } | null;

function Outcome({ result }: { result: CommandResponse | null }) {
  if (!result) return null;
  if (result.acknowledged) {
    return (
      <Chip tone="live" dot>
        thiết bị đã xác nhận{result.latency_ms != null ? ` (${result.latency_ms} ms)` : ""}
      </Chip>
    );
  }
  // Sent but unconfirmed. This is the honest case and it must be visible.
  return (
    <Chip tone="alert">
      đã gửi, chưa được xác nhận{result.status ? ` · ${result.status}` : ""}
    </Chip>
  );
}

export function DeviceControls({ device }: { device: Device | null }) {
  const [pending, setPending] = useState<Pending>(null);
  const [result, setResult] = useState<CommandResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [brightness, setBrightness] = useState(100);
  const [speed, setSpeed] = useState(60);
  const [line1, setLine1] = useState("");
  const [line2, setLine2] = useState("");
  const mounted = useRef(true);

  // Set true on every mount, not only at creation: React StrictMode (on in dev)
  // mounts, unmounts and remounts each component once. Clearing the flag in the
  // cleanup without setting it again left it false for the component's whole
  // life, so after the first command `pending` was never cleared and every
  // button stayed disabled behind a spinner.
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // Follow the device for the slider positions, but don't fight the user while
  // a command of theirs is in flight.
  useEffect(() => {
    if (pending || !device) return;
    setBrightness(device.light.brightness);
    if (device.fan.state === "on") setSpeed(device.fan.speed);
  }, [device, pending]);

  const run = async (what: string, call: () => Promise<CommandResponse>) => {
    setPending({ what, since: Date.now() });
    setError(null);
    setResult(null);
    try {
      const r = await call();
      if (mounted.current) setResult(r);
    } catch (e) {
      if (mounted.current) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (mounted.current) setPending(null);
    }
  };

  const offline = !device || !device.online;
  const busy = (what: string) => pending?.what === what;
  const anyBusy = pending !== null;

  const lightOn = device?.light.state === "on";
  const fanOn = device?.fan.state === "on";

  /* Turning on a light whose stored colour is still black would set every
   * channel to 0 -- the device reports "on" while the LED stays dark, which
   * looks like a failure. Send white in that case so "Bật đèn" actually
   * lights something. An existing colour is left alone. */
  const isBlack = !device || device.light.color_hex.toLowerCase() === "#000000";
  const onColor = isBlack ? "trắng" : undefined;

  return (
    <Card>
      <CardTitle
        eyebrow="Điều khiển"
        title="Thiết bị"
        aside={
          device ? (
            <div className="flex flex-wrap items-center justify-end gap-2">
              {/* The version the board itself reports, so an OTA update
               * shows here as soon as the rebooted node announces itself. */}
              {device.firmware ? (
                <Chip tone="select">Firmware v{device.firmware}</Chip>
              ) : null}
              <Chip tone={device.online ? "live" : "alert"} dot>
                {device.online ? "đang online" : "offline"}
              </Chip>
            </div>
          ) : (
            <Chip>chưa có thiết bị</Chip>
          )
        }
      />

      {offline ? (
        <p className="mb-5 rounded-field bg-pink/8 px-4 py-3 text-sm text-ink/70">
          {device
            ? `${device.device_id} không phản hồi. Lệnh vẫn được gửi lên MQTT nhưng sẽ không được xác nhận.`
            : "Gateway chưa nhận được thiết bị nào. Hãy chạy firmware trên ESP32 hoặc bật bộ mô phỏng (MOCK_MODE=true)."}
        </p>
      ) : null}

      {/* ------------------------------------------------------------ light */}
      <div className="mb-7">
        <div className="mb-3 flex items-center justify-between">
          <h3 className="font-display text-base font-semibold">Đèn RGB</h3>
          <span className="flex items-center gap-2">
            {device ? (
              <span
                aria-hidden
                className="h-5 w-5 rounded-full border border-ink/15"
                style={{
                  background: lightOn ? device.light.color_hex : "transparent",
                  opacity: lightOn ? 1 : 0.3,
                }}
              />
            ) : null}
            <Chip tone={lightOn ? "live" : "neutral"} dot={lightOn}>
              {device ? (lightOn ? "đang bật" : "đang tắt") : "—"}
            </Chip>
          </span>
        </div>

        <div className="flex flex-wrap gap-2.5">
          <Button
            variant={lightOn ? "secondary" : "primary"}
            disabled={anyBusy}
            onClick={() =>
              run("light", () =>
                setLight({
                  state: lightOn ? "off" : "on",
                  ...(lightOn ? {} : { color: onColor }),
                  brightness,
                  device_id: device?.device_id,
                }),
              )
            }
          >
            {busy("light") ? <Spinner /> : null}
            {lightOn ? "Tắt đèn" : "Bật đèn"}
          </Button>
        </div>

        <div className="mt-4">
          <label className="eyebrow mb-2 block" htmlFor="brightness">
            Độ sáng · <span className="nums">{brightness}%</span>
          </label>
          <input
            id="brightness"
            type="range"
            min={0}
            max={100}
            value={brightness}
            onChange={(e) => setBrightness(Number(e.target.value))}
            onMouseUp={() =>
              run("light", () =>
                setLight({ state: "on", color: onColor, brightness, device_id: device?.device_id }),
              )
            }
            onTouchEnd={() =>
              run("light", () =>
                setLight({ state: "on", color: onColor, brightness, device_id: device?.device_id }),
              )
            }
            disabled={anyBusy}
            className="h-2 w-full cursor-pointer appearance-none rounded-pill bg-ink/12 accent-purple"
          />
        </div>

        <div className="mt-4 flex flex-wrap gap-2">
          {COLORS.map((c) => {
            const active = lightOn && device?.light.color_hex.toLowerCase() === c.hex;
            return (
              <button
                key={c.name}
                title={c.label}
                aria-label={`Đổi màu đèn sang ${c.label}`}
                aria-pressed={active}
                disabled={anyBusy}
                onClick={() =>
                  run("color", () =>
                    setLight({ state: "on", color: c.name, brightness, device_id: device?.device_id }),
                  )
                }
                className={`h-11 w-11 rounded-pill border-2 transition-transform disabled:opacity-45 ${
                  active ? "border-purple scale-110" : "border-ink/12 hover:scale-105"
                }`}
                style={{ background: c.hex }}
              />
            );
          })}
        </div>
      </div>

      {/* -------------------------------------------------------------- fan */}
      <div className="mb-7 border-t border-ink/10 pt-6">
        <div className="mb-3 flex items-center justify-between">
          <h3 className="font-display text-base font-semibold">Quạt mini</h3>
          <Chip tone={fanOn ? "live" : "neutral"} dot={fanOn}>
            {device ? (fanOn ? `${device.fan.speed}%` : "đang tắt") : "—"}
          </Chip>
        </div>

        <Button
          variant={fanOn ? "secondary" : "primary"}
          disabled={anyBusy}
          onClick={() =>
            run("fan", () =>
              setFan({ state: fanOn ? "off" : "on", speed, device_id: device?.device_id }),
            )
          }
        >
          {busy("fan") ? <Spinner /> : null}
          {fanOn ? "Tắt quạt" : "Bật quạt"}
        </Button>

        <div className="mt-4">
          <label className="eyebrow mb-2 block" htmlFor="speed">
            Tốc độ · <span className="nums">{speed}%</span>
          </label>
          <input
            id="speed"
            type="range"
            min={0}
            max={100}
            step={5}
            value={speed}
            onChange={(e) => setSpeed(Number(e.target.value))}
            onMouseUp={() =>
              run("fan", () => setFan({ state: "on", speed, device_id: device?.device_id }))
            }
            onTouchEnd={() =>
              run("fan", () => setFan({ state: "on", speed, device_id: device?.device_id }))
            }
            disabled={anyBusy}
            className="h-2 w-full cursor-pointer appearance-none rounded-pill bg-ink/12 accent-purple"
          />
        </div>
      </div>

      {/* -------------------------------------------------------------- lcd */}
      <div className="border-t border-ink/10 pt-6">
        <h3 className="mb-3 font-display text-base font-semibold">
          Màn hình LCD <span className="text-sm font-normal text-ink/40">16×2</span>
        </h3>
        <div className="grid gap-2 sm:grid-cols-2">
          {[
            { id: "line1", value: line1, set: setLine1, ph: "Dòng 1" },
            { id: "line2", value: line2, set: setLine2, ph: "Dòng 2" },
          ].map((f) => (
            <input
              key={f.id}
              id={f.id}
              maxLength={16}
              value={f.value}
              placeholder={f.ph}
              onChange={(e) => f.set(e.target.value)}
              className="h-12 rounded-field border border-ink/12 bg-white/60 px-4 text-sm placeholder:text-ink/30"
            />
          ))}
        </div>
        <div className="mt-3 flex items-center gap-3">
          <Button
            variant="tertiary"
            size="sm"
            disabled={anyBusy || (!line1 && !line2)}
            onClick={() =>
              run("lcd", () => setLcd({ line1, line2, device_id: device?.device_id }))
            }
          >
            {busy("lcd") ? <Spinner /> : null}
            Gửi lên LCD
          </Button>
          <span className="text-xs text-ink/40 nums">
            {line1.length}/16 · {line2.length}/16
          </span>
        </div>
      </div>

      {/* ---------------------------------------------------------- outcome */}
      <div className="mt-6 flex min-h-8 flex-wrap items-center gap-2">
        {pending ? (
          <Chip tone="select" dot>
            đang chờ thiết bị xác nhận…
          </Chip>
        ) : (
          <Outcome result={result} />
        )}
        {error ? <Chip tone="alert">{error}</Chip> : null}
      </div>
    </Card>
  );
}
