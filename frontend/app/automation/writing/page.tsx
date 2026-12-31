"use client";

import { Alert, Card, Flex, Form, Input, Modal, Select } from "antd";
import Link from "next/link";
import { useEffect, useState } from "react";
import { AuthError, useAuth } from "@/components/auth-provider";
import { FormSection, StickySaveBar } from "@/components/design-system/forms";
import { PageHeader } from "@/components/design-system/page-header";
import { SectionTabs } from "@/components/design-system/section-tabs";
import { AUTOMATION_TABS } from "@/components/design-system/tabs-config";
import { LoadingState } from "@/components/design-system/states";
import {
  can,
  getAutomaticReplyPrompt,
  problemMessage,
  updateAutomaticReplyPrompt,
  type Problem,
} from "@/lib/api";
import { waitHoursLabel, waitHoursOptions } from "@/lib/ai-wait";

type Feedback =
  | { state: "idle" | "saving"; message?: string }
  | { state: "saved" | "error"; message: string };

const LIMIT = 4000;

type FormValues = { prompt: string; waitHours: number };
type Saved = FormValues & { min: number; max: number };

function CharacterFooter({ count }: { count: number }) {
  const nearLimit = count >= LIMIT * 0.9;
  return (
    <div className={`character-footer${nearLimit ? " character-footer--warning" : ""}`} aria-live="polite">
      {count}/{LIMIT}
    </div>
  );
}

export default function WritingPage() {
  const { session } = useAuth();
  const [form] = Form.useForm<FormValues>();
  const [loaded, setLoaded] = useState(false);
  const [saved, setSaved] = useState<Saved>({ prompt: "", waitHours: 6, min: 1, max: 72 });
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [feedback, setFeedback] = useState<Feedback>({ state: "idle" });
  const [length, setLength] = useState(0);
  const [cancelOpen, setCancelOpen] = useState(false);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    void getAutomaticReplyPrompt()
      .then((next) => {
        form.setFieldsValue({ prompt: next.automatic_reply_prompt, waitHours: next.reply_wait_hours });
        setSaved({
          prompt: next.automatic_reply_prompt,
          waitHours: next.reply_wait_hours,
          min: next.wait_hours_min,
          max: next.wait_hours_max,
        });
        setLength(next.automatic_reply_prompt.length);
        setLoaded(true);
      })
      .catch(setError);
  }, [form]);

  async function save(values: FormValues) {
    setSaving(true);
    setFeedback({ state: "saving", message: "Guardando revisión…" });
    setError(null);
    try {
      const result = await updateAutomaticReplyPrompt(values.prompt, values.waitHours);
      setSaved({
        prompt: result.automatic_reply_prompt,
        waitHours: result.reply_wait_hours,
        min: result.wait_hours_min,
        max: result.wait_hours_max,
      });
      setDirty(false);
      setFeedback({ state: "saved", message: "Revisión guardada." });
    } catch (problem) {
      setError(problem);
      setFeedback({ state: "error", message: "No se pudo guardar esta revisión." });
    } finally {
      setSaving(false);
    }
  }

  function requestCancel() {
    if (dirty) setCancelOpen(true);
  }

  function discardChanges() {
    form.setFieldsValue({ prompt: saved.prompt, waitHours: saved.waitHours });
    setLength(saved.prompt.length);
    setDirty(false);
    setFeedback({ state: "idle" });
    setCancelOpen(false);
  }

  if (!can(session, "manage_automation")) {
    return <AuthError error={{ detail: "No tenés permisos para editar instrucciones." }} />;
  }
  if (error && !loaded) return <AuthError error={error} />;
  if (!loaded) return <LoadingState layout="form" />;

  return (
    <Flex vertical gap="large">
      <PageHeader
        title="Respuestas automáticas"
        description="Cómo escribe la app cuando contesta sola: tono, largo y estilo."
        tabs={<SectionTabs label="Respuestas automáticas" tabs={AUTOMATION_TABS} dirty={dirty} />}
      />
      {error ? <Alert type="error" showIcon message={problemMessage(error as Problem)} /> : null}
      <section className="instruction-notice" aria-labelledby="instruction-notice-title">
        <h2 className="type-title" id="instruction-notice-title">La IA lee este texto</h2>
        <p>
          Cada cambio queda registrado. Estas instrucciones solo orientan el tono y la forma de las respuestas: la IA no
          tiene acceso a Gmail, archivos ni herramientas, y no puede saltearse las reglas de seguridad.
        </p>
      </section>
      <Card className="form-column" title="Cuándo pasa a una persona">
        <p>
          La app no contesta sola y te deja el correo en “Necesita atención” cuando el negocio pide una reunión o una
          fecha, habla de precios o cotizaciones, negocia, se queja, toca temas legales o de privacidad, pide un consejo
          técnico que no está en tus datos aprobados, mezcla varias consultas o no queda claro qué quiere. Tampoco
          contesta si no hay un dato aprobado que respalde la respuesta.
        </p>
        <p className="muted">
          Estas reglas las fija la app y no se pueden cambiar desde acá: lo que escribas abajo solo cambia cómo suena
          una respuesta, nunca cuándo se contesta. La firma de tu <Link href="/settings/profile">perfil comercial</Link>{" "}
          se agrega sola al final, así que no hace falta pedirla.
        </p>
      </Card>
      <Form
        form={form}
        layout="vertical"
        validateTrigger="onBlur"
        className="form-column"
        onValuesChange={(_, values) => {
          setLength(String(values.prompt ?? "").length);
          setDirty(true);
          setFeedback({ state: "idle" });
        }}
        onFinish={(values) => void save(values)}
      >
        <FormSection
          defaultOpen
          title="Instrucciones de escritura"
          description="Reglas para redactar respuestas cuando la política permite una propuesta automática."
        >
            <Form.Item
              name="prompt"
              label="Instrucciones de respuesta"
              extra="Indicá qué puede contestar y cuándo debe pedir revisión humana."
              rules={[
                { required: true, message: "Escribí las instrucciones." },
                { max: LIMIT, message: `No puede superar ${LIMIT} caracteres.` },
              ]}
            >
              <Input.TextArea rows={11} maxLength={LIMIT} showCount={false} />
            </Form.Item>
            <CharacterFooter count={length} />
        </FormSection>
        <FormSection
          title="Si la IA se queda sin cupo"
          description="Qué pasa con un correo cuando el proveedor de IA llegó a su límite de uso o no responde."
        >
          <p className="muted">
            El correo no se pierde ni se contesta mal: queda esperando su turno y la app lo vuelve a intentar sola apenas
            el proveedor tiene cupo, primero los más viejos. Mientras espera lo ves en Correos y podés contestarlo vos.
          </p>
          <Form.Item
            name="waitHours"
            label="Si sigue sin poder contestarse, pasa a una persona después de"
            extra={`Se cuenta desde que llegó el correo. Pasado ese tiempo queda en “Necesita atención” para que lo contestes vos. Ahora: ${waitHoursLabel(saved.waitHours)}.`}
            rules={[{ required: true, message: "Elegí cuánto puede esperar." }]}
          >
            <Select options={waitHoursOptions(saved.min, saved.max, saved.waitHours)} style={{ maxWidth: 240 }} />
          </Form.Item>
        </FormSection>
      </Form>
      <div className="form-column">
        <StickySaveBar
          dirty={dirty}
          feedback={saving ? { state: "saving", message: "Guardando revisión…" } : feedback}
          onSave={() => void form.submit()}
          onCancel={requestCancel}
        />
      </div>
      <Modal
        open={cancelOpen}
        title="Descartar cambios sin guardar"
        onCancel={() => setCancelOpen(false)}
        onOk={discardChanges}
        okText="Descartar cambios"
        cancelText="Seguir editando"
        okButtonProps={{ danger: true }}
      >
        <p>La revisión que editaste se perderá si descartás los cambios.</p>
      </Modal>
    </Flex>
  );
}
