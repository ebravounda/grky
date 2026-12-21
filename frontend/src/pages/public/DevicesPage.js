import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import api from "@/lib/api";
import { ArrowLeft, Search, Smartphone } from "lucide-react";
import { Input } from "@/components/ui/input";
import { DeviceCard, DeviceRequestDialog } from "@/components/DeviceShop";

const LOGO = "https://customer-assets-lxgj4vgw.emergentagent.net/job_likes-telecom-app/artifacts/szvng4fe_IMG_6073.png";

export default function DevicesPage() {
  const [items, setItems] = useState(null);
  const [q, setQ] = useState("");
  const [buy, setBuy] = useState(null);
  useEffect(() => { document.title = "Móviles libres al contado o a plazos · GoRoky"; api.get("/public/devices").then((r) => setItems(r.data.items || [])).catch(() => setItems([])); }, []);
  const shown = useMemo(() => (items || []).filter((d) => d.name.toLowerCase().includes(q.trim().toLowerCase())), [items, q]);

  return (
    <div className="min-h-screen bg-slate-50" data-testid="devices-page">
      <header className="fixed top-3 inset-x-3 z-50">
        <div className="max-w-7xl mx-auto h-16 px-4 sm:px-6 rounded-full backdrop-blur-xl bg-white/75 ring-1 ring-black/5 shadow-sm flex items-center justify-between">
          <Link to="/" className="flex items-center gap-2" data-testid="devices-header-home"><img src={LOGO} alt="GoRoky" className="h-8 w-auto" /></Link>
          <Link to="/" className="inline-flex items-center gap-1 text-sm font-bold text-slate-700 hover:text-[#015EEF]"><ArrowLeft size={15} /> Volver</Link>
        </div>
      </header>
      <section className="bg-[#05070D] text-white pt-36 pb-16">
        <div className="max-w-7xl mx-auto px-4 sm:px-6">
          <p className="text-xs font-bold uppercase tracking-[0.2em] text-[#FF7A00]">Catálogo</p>
          <h1 className="font-heading text-4xl sm:text-5xl lg:text-6xl font-black mt-3">Móviles</h1>
          <p className="text-slate-300 mt-3 max-w-xl">Los últimos smartphones al contado o financiados. Elige el tuyo y te llamamos para cerrar la compra.</p>
          <div className="relative mt-8 max-w-md">
            <Search size={16} className="absolute left-4 top-1/2 -translate-y-1/2 text-slate-400" />
            <Input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Buscar modelo…" className="pl-10 h-12 rounded-full bg-white text-slate-900" data-testid="devices-search" />
          </div>
        </div>
      </section>
      <main className="max-w-7xl mx-auto px-4 sm:px-6 py-12">
        {items === null && <p className="text-center text-slate-500 py-16">Cargando móviles…</p>}
        {items && shown.length === 0 && (
          <div className="text-center py-16 text-slate-500" data-testid="devices-empty"><Smartphone size={40} className="mx-auto mb-3 text-slate-300" />{items.length ? "Ningún modelo coincide con tu búsqueda." : "Pronto tendremos móviles disponibles."}</div>
        )}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 sm:gap-6">
          {shown.map((d) => <DeviceCard key={d.id} d={d} onBuy={setBuy} />)}
        </div>
      </main>
      <DeviceRequestDialog device={buy} onClose={() => setBuy(null)} />
    </div>
  );
}
