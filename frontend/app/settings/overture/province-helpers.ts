import type { SemanticLevel } from "@/components/design-system/status-badge";
import type { ProvinceCoverage } from "@/lib/api";

type State = ProvinceCoverage["state"];

export const PROVINCE_STATES: Record<State, { label: string; level: SemanticLevel }> = {
  READY: { label: "Con datos", level: "success" },
  QUEUED: { label: "En fila", level: "info" },
  IMPORTING: { label: "Cargando…", level: "info" },
  FAILED: { label: "Falló la carga", level: "danger" },
  MISSING: { label: "Sin datos", level: "inactive" },
};

const numberFormatter = new Intl.NumberFormat("es-AR");

/** What the button of a province says, or why it cannot be pressed. */
export function provinceAction(state: State, options: { hasVerifiedVersion: boolean }): { label: string; blockedReason: string | null } {
  if (state === "IMPORTING") return { label: "Cargando…", blockedReason: "Esta provincia se está cargando." };
  if (state === "QUEUED") return { label: "En fila", blockedReason: "Ya está en la fila: se carga cuando le llegue el turno." };
  const label = state === "READY" ? "Actualizar datos" : state === "FAILED" ? "Reintentar" : "Cargar datos";
  if (!options.hasVerifiedVersion) {
    return { label, blockedReason: "Todavía no hay una versión de datos que la app pueda cargar. La busca sola una vez por día." };
  }
  return { label, blockedReason: null };
}

/** A short line under the state: the place in line, the progress, or why the last load failed. */
export function provinceDetail(province: ProvinceCoverage): string | null {
  if (province.state === "QUEUED" && province.queue_position) {
    return province.queue_position === 1 ? "Es la próxima en cargarse." : `Puesto ${province.queue_position} en la fila.`;
  }
  if (province.state === "IMPORTING") {
    return province.streamed_count > 0 ? `${numberFormatter.format(province.streamed_count)} lugares leídos hasta ahora.` : "Empezando a descargar.";
  }
  if (province.state === "FAILED") return province.error || null;
  if (province.state === "READY" && province.error) {
    return `La última actualización falló y se siguen usando los datos anteriores. ${province.error}`;
  }
  return null;
}

/** Provinces "Cargar todas" would put in line: the ones without data or whose load failed. */
export function provincesToLoad(provinces: readonly ProvinceCoverage[]): ProvinceCoverage[] {
  return provinces.filter((province) => province.state === "MISSING" || province.state === "FAILED");
}

/** Whether the page should keep checking the server because something is waiting or loading. */
export function hasWorkInProgress(provinces: readonly ProvinceCoverage[]): boolean {
  return provinces.some((province) => province.state === "QUEUED" || province.state === "IMPORTING");
}
