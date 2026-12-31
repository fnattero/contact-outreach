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

const deadlineFormatter = new Intl.DateTimeFormat("es-AR", {
  weekday: "short",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
  timeZone: "America/Argentina/Buenos_Aires",
});

/** "mié, 14:30", in Buenos Aires time. */
export function formatWaitDeadline(value: string): string {
  return deadlineFormatter.format(new Date(value));
}
