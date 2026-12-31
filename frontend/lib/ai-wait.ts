/** How long work may wait for the AI provider's quota before it goes to a person. */

const STEPS = [1, 2, 6, 12, 24, 48, 72] as const;

export function waitHoursLabel(hours: number): string {
  if (hours >= 24 && hours % 24 === 0) {
    const days = hours / 24;
    return days === 1 ? "1 día" : `${days} días`;
  }
  return hours === 1 ? "1 hora" : `${hours} horas`;
}

/** The choices offered, inside the server's bounds, always including the saved value. */
export function waitHoursOptions(min: number, max: number, current: number): Array<{ value: number; label: string }> {
  const values = new Set<number>(STEPS.filter((hours) => hours >= min && hours <= max));
  values.add(current);
  return [...values].sort((a, b) => a - b).map((value) => ({ value, label: waitHoursLabel(value) }));
}

const ZONE = "America/Argentina/Buenos_Aires";
const timeFormatter = new Intl.DateTimeFormat("es-AR", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: ZONE });
const dayFormatter = new Intl.DateTimeFormat("en-CA", { timeZone: ZONE });
const weekdayFormatter = new Intl.DateTimeFormat("es-AR", { weekday: "long", timeZone: ZONE });

/** "hoy a las 16:30", "mañana a las 03:37" or "el jueves a las 03:37", in Buenos Aires time. */
export function formatWaitDeadline(value: string, now: Date = new Date()): string {
  const deadline = new Date(value);
  const time = timeFormatter.format(deadline);
  const day = dayFormatter.format(deadline);
  if (day === dayFormatter.format(now)) return `hoy a las ${time}`;
  if (day === dayFormatter.format(new Date(now.getTime() + 24 * 60 * 60 * 1000))) return `mañana a las ${time}`;
  return `el ${weekdayFormatter.format(deadline)} a las ${time}`;
}
