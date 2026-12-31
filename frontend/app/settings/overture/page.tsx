"use client";

import { Alert, Button, Card, Flex, Modal, Table } from "antd";
import { useCallback, useEffect, useState } from "react";
import { AuthError, useAuth } from "@/components/auth-provider";
import { DisabledReason } from "@/components/design-system/disabled-reason";
import { PageHeader } from "@/components/design-system/page-header";
import { EmptyState, LoadingState } from "@/components/design-system/states";
import { StatusBadge } from "@/components/design-system/status-badge";
import {
  can,
  getOvertureStatus,
  problemMessage,
  syncAllOverture,
  syncOverture,
  type OvertureStatus,
  type Problem,
  type ProvinceCoverage,
} from "@/lib/api";
import { hasWorkInProgress, PROVINCE_STATES, provinceAction, provinceDetail, provincesToLoad } from "./province-helpers";

const dateFormatter = new Intl.DateTimeFormat("es-AR", { dateStyle: "medium", timeZone: "America/Argentina/Buenos_Aires" });
const numberFormatter = new Intl.NumberFormat("es-AR");
const POLL_MS = 15_000;

export default function OvertureSettingsPage() {
  const { session } = useAuth();
  const allowed = can(session, "manage_integrations");
  const [status, setStatus] = useState<OvertureStatus | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [target, setTarget] = useState<ProvinceCoverage | null>(null);
  const [confirmAll, setConfirmAll] = useState(false);
  const [starting, setStarting] = useState(false);

  const load = useCallback(() => {
    void getOvertureStatus()
      .then((next) => {
        setStatus(next);
        setError(null);
      })
      .catch(setError)
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    if (allowed) load();
  }, [allowed, load]);

  const provinces = status?.provinces ?? [];
  const working = hasWorkInProgress(provinces);

  // While something waits or loads, check again from time to time so the list follows it.
  useEffect(() => {
    if (!allowed || !working) return;
    const timer = window.setInterval(load, POLL_MS);
    return () => window.clearInterval(timer);
  }, [allowed, working, load]);

  async function queue(action: () => Promise<unknown>) {
    setStarting(true);
    setError(null);
    try {
      await action();
    } catch (problem) {
      setError(problem);
    } finally {
      setStarting(false);
      setTarget(null);
      setConfirmAll(false);
      // The server is the one that knows what is waiting, loading or failed.
      load();
    }
  }

  if (!allowed) return <AuthError error={{ detail: "No tenés permisos para ver las zonas con datos." }} />;
  if (loading) return <LoadingState layout="detail" />;
  if (error && !status) return <AuthError error={error} />;
  if (!status) return null;

  const hasVerifiedVersion = status.latest_verified_release !== null;
  const ready = provinces.filter((province) => province.state === "READY").length;
  const pending = provincesToLoad(provinces);
  const loadAllBlocked = !hasVerifiedVersion
    ? "Todavía no hay una versión de datos que la app pueda cargar. La busca sola una vez por día."
    : pending.length === 0
      ? "Todas las provincias ya tienen datos o están en la fila."
      : null;

  return (
    <Flex vertical gap="large">
      <PageHeader
        title="Zonas con datos"
        description="Para buscar negocios en una provincia, la app guarda antes una copia de los negocios de esa provincia que publica Overture. Acá ves cuáles ya están y cargás las que falten."
        primaryAction={
          <DisabledReason disabled={loadAllBlocked !== null} reason={loadAllBlocked ?? ""}>
            <Button type="primary" onClick={() => setConfirmAll(true)}>Cargar todas las provincias</Button>
          </DisabledReason>
        }
      />
      {error ? <Alert type="error" showIcon message={problemMessage(error as Problem)} /> : null}
      {!hasVerifiedVersion ? (
        <Alert
          type="info"
          showIcon
          message="Todavía no hay una versión de datos para cargar"
          description="La app revisa sola una vez por día si Overture publicó datos que pueda leer. Cuando encuentre una versión vas a poder cargar provincias desde acá."
        />
      ) : null}
      <Card title={`Provincias (${ready} de ${provinces.length} con datos)`}>
        {provinces.length ? (
          <Table<ProvinceCoverage>
            rowKey="code"
            dataSource={provinces}
            pagination={false}
            scroll={{ x: 640 }}
            columns={[
              { title: "Provincia", dataIndex: "name" },
              {
                title: "Estado",
                dataIndex: "state",
                render: (state: ProvinceCoverage["state"], row) => {
                  const detail = provinceDetail(row);
                  return (
                    <>
                      <StatusBadge label={PROVINCE_STATES[state].label} level={PROVINCE_STATES[state].level} />
                      {detail ? <p className="muted">{detail}</p> : null}
                    </>
                  );
                },
              },
              {
                title: "Negocios",
                dataIndex: "place_count",
                align: "right",
                render: (count: number, row) => (row.state === "READY" ? <span className="data-text">{numberFormatter.format(count)}</span> : "—"),
              },
              {
                title: "Actualizado",
                dataIndex: "updated_at",
                render: (value: string | null, row) =>
                  value && row.state === "READY" ? <time className="data-text" dateTime={value}>{dateFormatter.format(new Date(value))}</time> : "—",
              },
              {
                title: "",
                render: (_: unknown, row) => {
                  const action = provinceAction(row.state, { hasVerifiedVersion });
                  return (
                    <DisabledReason disabled={action.blockedReason !== null} reason={action.blockedReason ?? ""}>
                      <Button size="small" onClick={() => setTarget(row)}>{action.label}</Button>
                    </DisabledReason>
                  );
                },
              },
            ]}
          />
        ) : (
          <EmptyState headline="No hay provincias configuradas" explanation="Cuando haya provincias disponibles van a aparecer acá." actionLabel="Ir al Resumen" actionHref="/dashboard" />
        )}
      </Card>
      <Card title="Atribución y licencias">
        {status.attribution ? (
          <>
            <p>{status.attribution.attribution}</p>
            <p className="muted">Versión {status.attribution.release_id}</p>
            {status.attribution.licenses.length ? <ul>{status.attribution.licenses.map((license) => <li key={license}>{license}</li>)}</ul> : null}
            {status.attribution.notices.length ? <ul>{status.attribution.notices.map((notice) => <li key={notice}>{notice}</li>)}</ul> : null}
          </>
        ) : <p className="muted">La atribución aparecerá acá cuando haya datos cargados.</p>}
      </Card>
      <Card title="Detalles técnicos">
        <details className="integration-technical">
          <summary>Mostrar identificadores y controles de importación</summary>
          <dl>
            <dt>Versión que se carga</dt><dd>{status.latest_verified_release ?? "Ninguna"}</dd>
            <dt>Snapshot activo</dt><dd>{status.active_snapshot_id ?? "Ninguno"}</dd>
            <dt>Último snapshot</dt><dd>{status.latest_snapshot_id ?? "Ninguno"}</dd>
            {status.release_checks.map((check, index) => <div key={`${check.latest_release}-${index}`}><dt>Control de versión</dt><dd>{check.status} · última publicada {check.latest_release || "—"} · cargable {check.importable_release || "ninguna"} · {check.created_at}{check.error ? ` · ${check.error}` : ""}</dd></div>)}
          </dl>
        </details>
      </Card>
      <Modal
        open={target !== null}
        title={target ? `Cargar los datos de ${target.name}` : ""}
        okText="Poner en la fila"
        cancelText="Cancelar"
        confirmLoading={starting}
        onOk={() => target && void queue(() => syncOverture(target.code))}
        onCancel={() => setTarget(null)}
      >
        <p>La app descarga de Overture los negocios de la provincia y los guarda. Puede tardar desde unos minutos hasta más de una hora en las provincias grandes.</p>
        <p>Las provincias se cargan de a una, en el orden en que las pediste. Mientras tanto podés seguir usando la app.</p>
      </Modal>
      <Modal
        open={confirmAll}
        title="Cargar todas las provincias"
        okText={`Poner ${pending.length} en la fila`}
        cancelText="Cancelar"
        confirmLoading={starting}
        onOk={() => void queue(syncAllOverture)}
        onCancel={() => setConfirmAll(false)}
      >
        <p>Se ponen en la fila las {pending.length} provincias que todavía no tienen datos o cuya carga falló. Las que ya tienen datos no se tocan.</p>
        <p>Se cargan de a una y en total puede tardar varias horas. Podés seguir usando la app; si alguna falla, vas a ver el motivo acá y podés reintentarla.</p>
      </Modal>
    </Flex>
  );
}
