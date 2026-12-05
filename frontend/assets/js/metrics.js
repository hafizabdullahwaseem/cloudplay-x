// Turns the backend's raw cumulative counters (/api/system) into rates.
// History lives in memory for this page session only and is labelled so.
export function createSampler(maxPoints = 60) {
  let prev = null;
  const hist = { cpu: [], ram: [], netRx: [], netTx: [], diskR: [], diskW: [] };
  const push = (arr, v) => { arr.push(v); if (arr.length > maxPoints) arr.shift(); };
  let latest = null;
  return {
    hist,
    get latest() { return latest; },
    add(sys) {
      const r = { cpu: null, ram: null, netRx: null, netTx: null, diskR: null, diskW: null, sys, hist };
      if (sys.memory) r.ram = (sys.memory.used_bytes / sys.memory.total_bytes) * 100;
      if (prev && sys.ts > prev.ts) {
        const dt = sys.ts - prev.ts;
        if (sys.cpu && prev.cpu && sys.cpu.total_jiffies > prev.cpu.total_jiffies)
          r.cpu = (100 * (sys.cpu.busy_jiffies - prev.cpu.busy_jiffies)) / (sys.cpu.total_jiffies - prev.cpu.total_jiffies);
        if (sys.network && prev.network) {
          r.netRx = Math.max(0, (sys.network.rx_bytes - prev.network.rx_bytes) / dt);
          r.netTx = Math.max(0, (sys.network.tx_bytes - prev.network.tx_bytes) / dt);
        }
        if (sys.disk_io && prev.disk_io) {
          r.diskR = Math.max(0, (sys.disk_io.read_bytes - prev.disk_io.read_bytes) / dt);
          r.diskW = Math.max(0, (sys.disk_io.write_bytes - prev.disk_io.write_bytes) / dt);
        }
      }
      prev = sys; latest = r;
      push(hist.cpu, r.cpu); push(hist.ram, r.ram); push(hist.netRx, r.netRx); push(hist.netTx, r.netTx);
      push(hist.diskR, r.diskR); push(hist.diskW, r.diskW);
      return r;
    },
    reset() { prev = null; latest = null; for (const k of Object.keys(hist)) hist[k].length = 0; },
  };
}
export const refreshMs = (prefs) => Math.max(2000, Math.min(60000, Number(prefs.get("refreshMs", 5000)) || 5000));
