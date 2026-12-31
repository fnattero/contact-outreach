import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import OvertureSettingsPage from "@/app/settings/overture/page";
import { hasWorkInProgress, provinceAction, provinceDetail, provincesToLoad } from "@/app/settings/overture/province-helpers";
import { getOvertureStatus, syncAllOverture, syncOverture, type OvertureStatus, type ProvinceCoverage } from "@/lib/api";

vi.mock("next/navigation", () => ({ usePathname: () => "/", useRouter: () => ({ push: vi.fn() }) }));
vi.mock("@/components/auth-provider", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/auth-provider")>();
  const { sessionFor } = await import("./session");
  return { ...actual, useAuth: () => ({ session: sessionFor("ADMIN"), loading: false, refresh: vi.fn(), signOut: vi.fn() }) };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, getOvertureStatus: vi.fn(), syncOverture: vi.fn(), syncAllOverture: vi.fn() };
});

function province(overrides: Partial<ProvinceCoverage> = {}): ProvinceCoverage {
  return {
    code: "02", name: "Ciudad de Buenos Aires", state: "MISSING", place_count: 0, release_id: null,
    updated_at: null, error: "", queue_position: null, streamed_count: 0, ...overrides,
  };
}

function status(overrides: Partial<OvertureStatus> = {}): OvertureStatus {
  return {
    provinces: [
      province({ state: "READY", place_count: 1200, updated_at: "2026-10-01T12:00:00Z" }),
      province({ code: "06", name: "Buenos Aires" }),
      province({ code: "10", name: "Catamarca", state: "FAILED", error: "No se pudo descargar." }),
    ],
    latest_verified_release: "2026-07-22.0",
    latest_snapshot_id: null, active_snapshot_id: null, attribution: null, release_checks: [], partitions: [],
    ...overrides,
  };
}

beforeEach(() => {
  vi.mocked(getOvertureStatus).mockReset().mockResolvedValue(status());
  vi.mocked(syncOverture).mockReset();
  vi.mocked(syncAllOverture).mockReset();
});

describe("province helpers", () => {
  it("words the button by state and says why it is blocked", () => {
    const ok = { hasVerifiedVersion: true };
    expect(provinceAction("MISSING", ok)).toEqual({ label: "Cargar datos", blockedReason: null });
    expect(provinceAction("READY", ok).label).toBe("Actualizar datos");
    expect(provinceAction("FAILED", ok).label).toBe("Reintentar");
    expect(provinceAction("IMPORTING", ok).blockedReason).toMatch(/se está cargando/);
    expect(provinceAction("QUEUED", ok).blockedReason).toMatch(/Ya está en la fila/);
    expect(provinceAction("MISSING", { hasVerifiedVersion: false }).blockedReason).toMatch(/versión de datos/);
  });

  it("explains the place in line, the progress and a failed update", () => {
    expect(provinceDetail(province({ state: "QUEUED", queue_position: 1 }))).toBe("Es la próxima en cargarse.");
    expect(provinceDetail(province({ state: "QUEUED", queue_position: 3 }))).toBe("Puesto 3 en la fila.");
    expect(provinceDetail(province({ state: "IMPORTING", streamed_count: 12000 }))).toMatch(/12\.000 lugares leídos/);
    expect(provinceDetail(province({ state: "FAILED", error: "Sin conexión." }))).toBe("Sin conexión.");
    expect(provinceDetail(province({ state: "READY", error: "Se cortó." }))).toMatch(/se siguen usando los datos anteriores/);
    expect(provinceDetail(province({ state: "READY" }))).toBeNull();
  });

  it("knows which provinces 'load all' takes and when to keep checking", () => {
    const list = [
      province({ code: "a", state: "READY" }),
      province({ code: "b", state: "MISSING" }),
      province({ code: "c", state: "FAILED" }),
      province({ code: "d", state: "QUEUED" }),
    ];
    expect(provincesToLoad(list).map((item) => item.code)).toEqual(["b", "c"]);
    expect(hasWorkInProgress(list)).toBe(true);
    expect(hasWorkInProgress(list.slice(0, 3))).toBe(false);
  });
});

describe("zones page", () => {
  it("lists every province with its state and how many are ready", async () => {
    render(createElement(OvertureSettingsPage));

    expect(await screen.findByText("Provincias (1 de 3 con datos)")).toBeInTheDocument();
    expect(screen.getByText("Con datos")).toBeInTheDocument();
    expect(screen.getByText("1.200")).toBeInTheDocument();
    expect(screen.getByText("Sin datos")).toBeInTheDocument();
    expect(screen.getByText("Falló la carga")).toBeInTheDocument();
    expect(screen.getByText("No se pudo descargar.")).toBeInTheDocument();
    expect(screen.queryByText("Particiones importadas")).toBeNull();
  });

  it("puts a province in line after a confirmation and shows what the server reports", async () => {
    vi.mocked(syncOverture).mockResolvedValue({ status: "queued", queued: ["06"], already_open: [] });
    render(createElement(OvertureSettingsPage));

    const row = (await screen.findByText("Buenos Aires")).closest("tr") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Cargar datos" }));
    const dialog = await screen.findByRole("dialog");
    expect(syncOverture).not.toHaveBeenCalled();
    vi.mocked(getOvertureStatus).mockResolvedValue(
      status({
        provinces: [
          province({ state: "READY", place_count: 1200 }),
          province({ code: "06", name: "Buenos Aires", state: "QUEUED", queue_position: 1 }),
        ],
      }),
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Poner en la fila" }));

    await waitFor(() => expect(syncOverture).toHaveBeenCalledWith("06"));
    expect(await screen.findByText("Es la próxima en cargarse.")).toBeInTheDocument();
    expect(screen.getByText("En fila", { selector: ".status-badge *, .status-badge" })).toBeInTheDocument();
  });

  it("loads every province without data from one button, after saying how many", async () => {
    vi.mocked(syncAllOverture).mockResolvedValue({ status: "queued", queued: ["06", "10"], already_open: [] });
    render(createElement(OvertureSettingsPage));

    fireEvent.click(await screen.findByRole("button", { name: "Cargar todas las provincias" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/las 2 provincias que todavía no tienen datos/)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Poner 2 en la fila" }));

    await waitFor(() => expect(syncAllOverture).toHaveBeenCalledTimes(1));
  });

  it("disables 'load all', with the reason, when every province has data", async () => {
    vi.mocked(getOvertureStatus).mockResolvedValue(status({ provinces: [province({ state: "READY", place_count: 10 })] }));
    render(createElement(OvertureSettingsPage));

    expect(await screen.findByRole("button", { name: "Cargar todas las provincias" })).toBeDisabled();
  });

  it("blocks loading, with the reason, until a verified version exists", async () => {
    vi.mocked(getOvertureStatus).mockResolvedValue(status({ latest_verified_release: null }));
    render(createElement(OvertureSettingsPage));

    expect(await screen.findByText("Todavía no hay una versión de datos para cargar")).toBeInTheDocument();
    const row = screen.getByText("Buenos Aires").closest("tr") as HTMLElement;
    expect(within(row).getByRole("button", { name: "Cargar datos" })).toBeDisabled();
  });
});
