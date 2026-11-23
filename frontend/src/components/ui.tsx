"use client";

/*
 * The design system's primitives, and the only place these shapes are defined.
 *
 * Button hierarchy, from the reference board: cyan filled for the primary
 * action, ink filled for a secondary one, purple outline for a tertiary.
 * Heights are 48-52px, which is also the minimum touch target.
 */

import type { ButtonHTMLAttributes, ReactNode } from "react";

type Variant = "primary" | "secondary" | "tertiary" | "danger" | "ghost";
type Size = "md" | "sm";

const VARIANTS: Record<Variant, string> = {
  primary: "bg-cyan text-ink hover:brightness-95 active:brightness-90",
  secondary: "bg-ink text-white hover:bg-ink/90 active:bg-ink/80",
  tertiary: "border-2 border-purple text-purple bg-transparent hover:bg-purple/8",
  danger: "bg-pink text-white hover:brightness-95",
  ghost: "text-ink/60 hover:text-ink hover:bg-ink/5",
};

const SIZES: Record<Size, string> = {
  md: "h-[52px] px-6 text-[0.9375rem]",
  sm: "h-[40px] px-4 text-sm",
};

export function Button({
  variant = "primary",
  size = "md",
  className = "",
  children,
  ...rest
}: {
  variant?: Variant;
  size?: Size;
  children: ReactNode;
} & ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      className={[
        "inline-flex items-center justify-center gap-2 rounded-pill font-medium",
        "transition-[filter,background-color,color,border-color] duration-150",
        "disabled:cursor-not-allowed disabled:opacity-45",
        VARIANTS[variant],
        SIZES[size],
        className,
      ].join(" ")}
      {...rest}
    >
      {children}
    </button>
  );
}

export function Card({
  children,
  className = "",
  as: Tag = "section",
}: {
  children: ReactNode;
  className?: string;
  as?: "section" | "div" | "article" | "aside";
}) {
  return <Tag className={`card p-6 sm:p-7 ${className}`}>{children}</Tag>;
}

export function CardTitle({
  eyebrow,
  title,
  aside,
}: {
  eyebrow?: string;
  title: string;
  aside?: ReactNode;
}) {
  return (
    // flex-wrap: at 375px the title plus a three-button range picker does not
    // fit on one line, and without it the aside pushed the card wider than the
    // viewport instead of dropping below.
    <header className="mb-5 flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
      <div className="min-w-0">
        {eyebrow ? <p className="eyebrow mb-1.5">{eyebrow}</p> : null}
        <h2 className="font-display text-[1.375rem] leading-tight font-semibold text-ink">
          {title}
        </h2>
      </div>
      {aside ? <div className="shrink-0">{aside}</div> : null}
    </header>
  );
}

/** A small status chip. `tone` maps onto the palette, never a new colour. */
export function Chip({
  children,
  tone = "neutral",
  dot = false,
}: {
  children: ReactNode;
  tone?: "neutral" | "live" | "select" | "alert";
  dot?: boolean;
}) {
  const tones = {
    neutral: "bg-ink/8 text-ink/70",
    live: "bg-cyan/25 text-ink",
    select: "bg-purple/12 text-purple",
    alert: "bg-pink/12 text-pink",
  } as const;
  const dots = {
    neutral: "bg-ink/40",
    live: "bg-cyan",
    select: "bg-purple",
    alert: "bg-pink",
  } as const;
  return (
    <span
      className={`inline-flex h-7 items-center gap-1.5 rounded-pill px-3 text-xs font-medium ${tones[tone]}`}
    >
      {dot ? <span className={`h-1.5 w-1.5 rounded-full ${dots[tone]}`} /> : null}
      {children}
    </span>
  );
}

/** Shown instead of a number when a reading is genuinely absent. An absent
 *  reading is never rendered as 0 -- that would be a lie about the sensor. */
export function NoValue({ hint = "chưa có dữ liệu" }: { hint?: string }) {
  return <span className="text-ink/30">— <span className="text-xs">{hint}</span></span>;
}

export function Spinner({ className = "" }: { className?: string }) {
  return (
    <span
      role="status"
      aria-label="đang xử lý"
      className={`inline-block h-4 w-4 animate-spin rounded-full border-2 border-current border-t-transparent ${className}`}
    />
  );
}
