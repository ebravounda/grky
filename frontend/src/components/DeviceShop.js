import { useState } from "react";
import api, { apiErr } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription } from "@/components/ui/dialog";
import { CheckCircle2, Smartphone } from "lucide-react";
import { toast } from "sonner";

export const eur = (n) => `${Number(n).toFixed(2).replace(".", ",")} €`;

export const DeviceCard = ({ d, onBuy }) => (
  <div className="group rounded-3xl bg-white ring-1 ring-black/5 p-5 flex flex-col hover:-translate-y-1 hover:shadow-xl transition-[transform,box-shadow] duration-300" data-testid={`device-card-${d.id}`}>
    <div className="aspect-square rounded-2xl bg-slate-50 grid place-items-center overflow-hidden mb-4">
      {d.imageUrl ? <img src={d.imageUrl} alt={d.name} loading="lazy" className="h-full w-full object-contain p-4 group-hover:scale-105 transition-transform duration-500" /> : <Smartphone size={56} className="text-slate-300" />}
    </div>
    <h3 className="font-heading font-bold text-slate-900 leading-tight">{d.name}</h3>
    <div className="mt-2 space-y-0.5 flex-1">
      {d.monthlyPrice != null && <p className="text-2xl font-black text-[#015EEF]" data-testid={`device-monthly-${d.id}`}>{eur(d.monthlyPrice)}<span className="text-sm font-semibold text-slate-500">/mes{d.months ? ` · ${d.months} meses` : ""}</span></p>}
      {d.cashPrice != null && <p className={d.monthlyPrice != null ? "text-sm text-slate-600" : "text-2xl font-black text-[#015EEF]"} data-testid={`device-cash-${d.id}`}>{d.monthlyPrice != null ? "o " : ""}{eur(d.cashPrice)} al contado</p>}
      {d.cashPrice == null && d.monthlyPrice == null && <p className="text-sm text-slate-600">Consulta precio</p>}
      <p className="text-[11px] text-slate-400">IVA incluido</p>
    </div>
    <Button disabled={d.outOfStock} onClick={() => onBuy(d)} data-testid={`device-buy-${d.id}`} className="mt-4 rounded-full bg-[#FF7A00] hover:bg-[#e66e00] text-white font-bold">
      {d.outOfStock ? "Sin stock" : "Lo quiero"}
    </Button>
  </div>
);

const EMPTY = { name: "", surname: "", phone: "", email: "", dni: "", province: "", variant: "", comment: "", payment: "contado", privacy: false };

export const DeviceRequestDialog = ({ device, onClose }) => {
  const [f, setF] = useState(EMPTY);
  const [sending, setSending] = useState(false);
  const [done, setDone] = useState(false);
  const set = (k) => (e) => setF({ ...f, [k]: e?.target ? e.target.value : e });
  const close = () => { setF(EMPTY); setDone(false); onClose(); };

  const submit = async (e) => {
    e.preventDefault();
    if (!f.privacy) return toast.error("Acepta la política de privacidad");
    setSending(true);
    try {
      await api.post("/public/device-request", { ...f, privacyAccepted: f.privacy, deviceId: device.id, deviceName: device.name });
      setDone(true);
    } catch (err) { toast.error(apiErr(err)); } finally { setSending(false); }
  };

  return (
    <Dialog open={!!device} onOpenChange={(o) => !o && close()}>
      <DialogContent className="max-w-lg max-h-[90vh] overflow-y-auto" data-testid="device-request-dialog">
        <DialogHeader>
          <DialogTitle>{done ? "¡Solicitud enviada!" : `Solicitar ${device?.name || ""}`}</DialogTitle>
          <DialogDescription>{done ? "Te contactaremos muy pronto para cerrar la compra." : "Déjanos tus datos y te llamamos para confirmar la compra."}</DialogDescription>
        </DialogHeader>
        {done ? (
          <div className="py-6 text-center space-y-4" data-testid="device-request-success">
            <CheckCircle2 size={48} className="mx-auto text-emerald-500" />
            <Button onClick={close} className="rounded-full">Cerrar</Button>
          </div>
        ) : (
          <form onSubmit={submit} className="space-y-3">
            {device?.cashPrice != null && device?.monthlyPrice != null && (
              <div className="grid grid-cols-2 gap-2">
                {[["financiado", `${eur(device.monthlyPrice)}/mes`], ["contado", `${eur(device.cashPrice)} contado`]].map(([k, t]) => (
                  <button type="button" key={k} onClick={() => setF({ ...f, payment: k })} data-testid={`device-pay-${k}`}
                    className={`rounded-xl border px-3 py-2 text-sm font-semibold transition-colors ${f.payment === k ? "border-[#015EEF] bg-[#015EEF]/5 text-[#015EEF]" : "border-border"}`}>{t}</button>
                ))}
              </div>
            )}
            <div className="grid grid-cols-2 gap-2">
              <Input required placeholder="Nombre" value={f.name} onChange={set("name")} data-testid="device-req-name" />
              <Input placeholder="Apellidos" value={f.surname} onChange={set("surname")} data-testid="device-req-surname" />
              <Input required type="tel" placeholder="Teléfono" value={f.phone} onChange={set("phone")} data-testid="device-req-phone" />
              <Input required type="email" placeholder="Email" value={f.email} onChange={set("email")} data-testid="device-req-email" />
              <Input placeholder="DNI / NIE" value={f.dni} onChange={set("dni")} data-testid="device-req-dni" />
              <Input placeholder="Provincia" value={f.province} onChange={set("province")} data-testid="device-req-province" />
            </div>
            <Input placeholder="Color y capacidad (opcional)" value={f.variant} onChange={set("variant")} data-testid="device-req-variant" />
            <Textarea rows={2} placeholder="Comentario (opcional)" value={f.comment} onChange={set("comment")} data-testid="device-req-comment" />
            <label className="flex items-start gap-2 text-xs text-slate-600">
              <Checkbox checked={f.privacy} onCheckedChange={set("privacy")} data-testid="device-req-privacy" />
              Acepto que GoRoky use mis datos para gestionar esta solicitud de compra.
            </label>
            <Button type="submit" disabled={sending} className="w-full rounded-full bg-[#FF7A00] hover:bg-[#e66e00] font-bold" data-testid="device-req-submit">{sending ? "Enviando…" : "Enviar solicitud"}</Button>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
};
