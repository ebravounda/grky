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
export const TERMS = [12, 24, 36, 48];
// Precio total del equipo: contado, o cuota de Likes × meses si solo viene financiado
export const totalPrice = (d) => d.cashPrice ?? (d.monthlyPrice != null && d.months ? d.monthlyPrice * d.months : null);
export const quota = (d, n) => { const t = totalPrice(d); return t != null ? Math.ceil((t / n) * 100) / 100 : null; };

export const DeviceCard = ({ d, onBuy }) => (
  <div className="group rounded-3xl bg-white ring-1 ring-black/5 p-5 flex flex-col hover:-translate-y-1 hover:shadow-xl transition-[transform,box-shadow] duration-300" data-testid={`device-card-${d.id}`}>
    <div className="aspect-square rounded-2xl bg-slate-50 grid place-items-center overflow-hidden mb-4">
      {d.imageUrl ? <img src={d.imageUrl} alt={d.name} loading="lazy" className="h-full w-full object-contain p-4 group-hover:scale-105 transition-transform duration-500" /> : <Smartphone size={56} className="text-slate-300" />}
    </div>
    <span className="self-start mb-2 text-[10px] font-black uppercase tracking-wider rounded-full bg-emerald-100 text-emerald-700 px-2.5 py-1" data-testid={`device-financiable-${d.id}`}>Financiable</span>
    <h3 className="font-heading font-bold text-slate-900 leading-tight">{d.name}</h3>
    <div className="mt-2 space-y-1 flex-1">
      {totalPrice(d) != null ? (
        <>
          <p className="text-2xl font-black text-[#015EEF]" data-testid={`device-monthly-${d.id}`}>desde {eur(quota(d, 48))}<span className="text-sm font-semibold text-slate-500">/mes</span></p>
          <div className="grid grid-cols-2 gap-1 text-[11px]" data-testid={`device-terms-${d.id}`}>
            {TERMS.map((n) => <span key={n} className="rounded-md bg-slate-100 px-1.5 py-1 text-slate-700"><b>{n}</b> cuotas · {eur(quota(d, n))}</span>)}
          </div>
          <p className="text-sm text-slate-600" data-testid={`device-cash-${d.id}`}>o {eur(totalPrice(d))} al contado</p>
        </>
      ) : <p className="text-sm text-slate-600">Consulta precio</p>}
      <p className="text-[11px] text-slate-400">IVA incluido</p>
    </div>
    <Button disabled={d.outOfStock} onClick={() => onBuy(d)} data-testid={`device-buy-${d.id}`} className="mt-4 rounded-full bg-[#FF7A00] hover:bg-[#e66e00] text-white font-bold">
      {d.outOfStock ? "Sin stock" : "Lo quiero"}
    </Button>
  </div>
);

const EMPTY = { name: "", surname: "", phone: "", email: "", dni: "", province: "", variant: "", comment: "", payment: "24", privacy: false };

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
      const pay = f.payment === "contado" ? `contado · ${eur(totalPrice(device) || 0)}` : `financiado ${f.payment} cuotas · ${eur(quota(device, Number(f.payment)) || 0)}/mes`;
      await api.post("/public/device-request", { ...f, payment: pay, privacyAccepted: f.privacy, deviceId: device.id, deviceName: device.name });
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
            {device && totalPrice(device) != null && (
              <div className="grid grid-cols-5 gap-1.5">
                {[...TERMS.map((n) => [String(n), `${n} cuotas`, `${eur(quota(device, n))}/mes`]), ["contado", "Contado", eur(totalPrice(device))]].map(([k, t, sub]) => (
                  <button type="button" key={k} onClick={() => setF({ ...f, payment: k })} data-testid={`device-pay-${k}`}
                    className={`rounded-xl border px-1 py-2 text-xs font-semibold leading-tight transition-colors ${f.payment === k ? "border-[#015EEF] bg-[#015EEF]/5 text-[#015EEF]" : "border-border"}`}>{t}<span className="block font-normal text-[10px] text-slate-500">{sub}</span></button>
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
