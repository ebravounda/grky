import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import api from "@/lib/api";
import { ArrowUpRight } from "lucide-react";
import { DeviceCard, DeviceRequestDialog } from "@/components/DeviceShop";

export default function DevicesSection() {
  const [items, setItems] = useState([]);
  const [buy, setBuy] = useState(null);
  useEffect(() => { api.get("/public/devices").then((r) => setItems(r.data.items || [])).catch(() => setItems([])); }, []);
  if (!items.length) return null;
  return (
    <section id="moviles" className="py-24 bg-slate-50" data-testid="devices-landing-section">
      <div className="max-w-7xl mx-auto px-4 sm:px-6">
        <div className="flex flex-wrap items-end justify-between gap-4 mb-10">
          <div>
            <p className="text-xs font-bold uppercase tracking-[0.2em] text-[#FF7A00]">Móviles</p>
            <h2 className="font-heading text-3xl sm:text-4xl font-black text-slate-900 mt-2">Estrena móvil con GoRoky</h2>
            <p className="text-slate-600 mt-2">Al contado o a plazos. Te lo enviamos a casa.</p>
          </div>
          <Link to="/moviles" className="inline-flex items-center gap-1 font-bold text-[#015EEF] hover:underline" data-testid="devices-see-all">Ver todos los móviles <ArrowUpRight size={16} /></Link>
        </div>
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 sm:gap-6">
          {items.slice(0, 4).map((d) => <DeviceCard key={d.id} d={d} onBuy={setBuy} />)}
        </div>
      </div>
      <DeviceRequestDialog device={buy} onClose={() => setBuy(null)} />
    </section>
  );
}
