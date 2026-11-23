"use client";

/*
 * Automation rules: list, enable/disable, delete, and add a simple one.
 *
 * The builder only offers single-condition rules, which is a deliberate limit
 * rather than an unfinished feature: the DSL supports all/any/not nesting, and
 * anything beyond one condition is far easier to express in Vietnamese through
 * the assistant ("nếu trên 30 độ và có người thì bật quạt") than through a
 * form. Every rule is checked by the gateway's own /validate before it is
 * saved, so what the UI accepts and what the engine accepts cannot diverge.
 */

import { useCallback, useEffect, useState } from "react";

import {
  createAutomation,
  deleteAutomation,
  listAutomations,
  toggleAutomation,
  validateAutomation,
} from "@/lib/api";
import type { Automation } from "@/lib/types";
import { Button, Card, CardTitle, Chip, Spinner } from "./ui";

const METRICS = [
  { key: "temperature_c", label: "Nhiệt độ (°C)" },
  { key: "humidity_pct", label: "Độ ẩm (%)" },
  { key: "light_raw", label: "Ánh sáng (ADC)" },
  { key: "motion", label: "Chuyển động" },
];
const OPS = [">", ">=", "<", "<=", "==", "!="];
const ACTIONS = [
  { key: "set_fan:on", label: "Bật quạt", action: "set_fan", params: { state: "on" } },
  { key: "set_fan:off", label: "Tắt quạt", action: "set_fan", params: { state: "off" } },
  { key: "set_light:on", label: "Bật đèn", action: "set_light", params: { state: "on" } },
  { key: "set_light:off", label: "Tắt đèn", action: "set_light", params: { state: "off" } },
];

export function Automations({ tick }: { tick: number }) {
  const [rules, setRules] = useState<Automation[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);

  const [name, setName] = useState("");
  const [metric, setMetric] = useState("temperature_c");
  const [op, setOp] = useState(">");
  const [value, setValue] = useState("30");
  const [actionKey, setActionKey] = useState("set_fan:on");

  const load = useCallback(() => {
    listAutomations()
      .then((r) => {
        setRules(r.automations);
        setError(null);
      })
      .catch((e) => setError(e.message));
  }, []);

  useEffect(load, [load, tick]);

  const save = async () => {
    setSaving(true);
    setError(null);
    const chosen = ACTIONS.find((a) => a.key === actionKey)!;
    const condition =
      metric === "motion"
        ? { metric, op: "==", value: value === "false" ? false : true }
        : { metric, op, value: Number(value) };
    const action = { action: chosen.action, params: chosen.params };

    try {
      const check = await validateAutomation(condition, action);
      if (!check.valid) {
        setError(check.error ?? "Luật không hợp lệ");
        return;
      }
      await createAutomation({
        name: name.trim() || check.human || "Luật mới",
        condition,
        action,
        enabled: true,
      });
      setOpen(false);
      setName("");
      load();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Card>
      <CardTitle
        eyebrow="Tự động hoá"
        title="Luật đang chạy"
        aside={
          <Button variant={open ? "ghost" : "tertiary"} size="sm" onClick={() => setOpen(!open)}>
            {open ? "Đóng" : "Thêm luật"}
          </Button>
        }
      />

      {open ? (
        <div className="mb-5 rounded-field bg-ink/4 p-4">
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="Tên luật (không bắt buộc)"
            className="mb-3 h-11 w-full rounded-field border border-ink/12 bg-white/70 px-3 text-sm placeholder:text-ink/30"
          />
          <div className="grid gap-2 sm:grid-cols-[1fr_auto_1fr]">
            <select
              value={metric}
              onChange={(e) => setMetric(e.target.value)}
              className="h-11 rounded-field border border-ink/12 bg-white/70 px-3 text-sm"
            >
              {METRICS.map((m) => (
                <option key={m.key} value={m.key}>
                  {m.label}
                </option>
              ))}
            </select>

            {metric === "motion" ? (
              <select
                value={value}
                onChange={(e) => setValue(e.target.value)}
                className="h-11 rounded-field border border-ink/12 bg-white/70 px-3 text-sm sm:col-span-2"
              >
                <option value="true">có chuyển động</option>
                <option value="false">không có chuyển động</option>
              </select>
            ) : (
              <>
                <select
                  value={op}
                  onChange={(e) => setOp(e.target.value)}
                  className="h-11 rounded-field border border-ink/12 bg-white/70 px-3 text-center font-mono text-sm"
                >
                  {OPS.map((o) => (
                    <option key={o} value={o}>
                      {o}
                    </option>
                  ))}
                </select>
                <input
                  type="number"
                  value={value}
                  onChange={(e) => setValue(e.target.value)}
                  className="h-11 rounded-field border border-ink/12 bg-white/70 px-3 text-sm nums"
                />
              </>
            )}
          </div>

          <p className="eyebrow mt-4 mb-2">thì</p>
          <div className="flex flex-wrap gap-2">
            {ACTIONS.map((a) => (
              <button
                key={a.key}
                onClick={() => setActionKey(a.key)}
                className={`h-10 rounded-pill px-4 text-sm font-medium transition-colors ${
                  actionKey === a.key
                    ? "bg-purple text-white"
                    : "bg-white/70 text-ink/70 hover:bg-white"
                }`}
              >
                {a.label}
              </button>
            ))}
          </div>

          <div className="mt-4">
            <Button size="sm" onClick={save} disabled={saving}>
              {saving ? <Spinner /> : null} Lưu luật
            </Button>
          </div>
        </div>
      ) : null}

      {error ? <p className="mb-3 text-sm text-pink">{error}</p> : null}

      {rules === null ? (
        <p className="flex items-center gap-2 py-6 text-sm text-ink/40">
          <Spinner /> đang tải
        </p>
      ) : rules.length === 0 ? (
        <p className="py-6 text-sm text-ink/40">
          Chưa có luật nào. Bạn có thể thêm ở đây, hoặc nói với trợ lý: “nếu trên 30 độ thì bật
          quạt”.
        </p>
      ) : (
        <ul className="space-y-2">
          {rules.map((r) => (
            <li key={r.id} className="rounded-field bg-ink/4 px-4 py-3">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <p className="truncate font-medium text-ink">{r.name || r.id}</p>
                  <p className="mt-0.5 text-xs leading-snug text-ink/55">
                    {r.human ?? describe(r)}
                  </p>
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <Chip tone={r.enabled ? "live" : "neutral"} dot={r.enabled}>
                      {r.enabled ? "đang bật" : "đã tắt"}
                    </Chip>
                    <span className="text-xs text-ink/35 nums">đã chạy {r.fire_count} lần</span>
                    {r.source && r.source !== "user" ? <Chip tone="select">{r.source}</Chip> : null}
                  </div>
                </div>
                <div className="flex shrink-0 flex-col gap-1.5">
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => toggleAutomation(r.id, !r.enabled).then(load).catch((e) => setError(e.message))}
                  >
                    {r.enabled ? "Tắt" : "Bật"}
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    className="text-pink hover:bg-pink/8 hover:text-pink"
                    onClick={() => deleteAutomation(r.id).then(load).catch((e) => setError(e.message))}
                  >
                    Xoá
                  </Button>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </Card>
  );
}

/** Fallback description when the gateway did not supply a human-readable one. */
function describe(r: Automation): string {
  const c = r.condition as any;
  const a = Array.isArray(r.action) ? r.action[0] : (r.action as any);
  const cond =
    c?.metric != null ? `${c.metric} ${c.op} ${JSON.stringify(c.value)}` : "điều kiện phức hợp";
  return `Nếu ${cond} → ${a?.action ?? "?"} ${JSON.stringify(a?.params ?? {})}`;
}
