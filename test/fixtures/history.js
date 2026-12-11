export function closedDay(id, kwh) {
  return { id, kwh, closed_at: Date.parse(`${id}T00:00:00Z`) + 36 * 3_600_000, closed_kwh: kwh };
}
