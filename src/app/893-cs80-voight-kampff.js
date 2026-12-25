  // ======================================================================
  // (245) Voight-Kampff: the Yamaha CS-80, the best synth in Blade Runner (1982).
  // Vangelis's voice: two saws a few cents apart with cross-modulation (VCO 2 bending
  // VCO 1), a 24 dB filter that swells with the note, the CS-80's delayed vibrato,
  // portamento between notes, and its famous stereo chorus. One engine, one tab,
  // and a shelf of Blade Runner sounds in the browser.
  // ======================================================================
  const CS80 = { name: "CS-80 Vangelis", short: "CS-80", after: "after Yamaha CS-80 · Blade Runner",
    knobs: [["xmod","Cross mod",0.5],["bright","Bright",0.5],["vib","Vibrato",0.4],["porta","Porta",0.2],["chorus","Chorus",0.7],["attack","Attack",0.35],["release","Release",0.6]] };
  Object.assign(ENGINES, { cs80: CS80 });
  Object.assign(TAB_SUB, { cs80: "CS-80" });
  {
    let saved = null; try { saved = JSON.parse(localStorage.getItem("nightbloom") || "null"); } catch (e) {}
    state.params.cs80 = Object.fromEntries(CS80.knobs.map(([k, , v]) => [k, v]));
    if (saved && saved.params && saved.params.cs80) Object.assign(state.params.cs80, saved.params.cs80);
    state.layers.cs80 = { on: false, level: 0.8 };
    if (saved && saved.layers && saved.layers.cs80) Object.assign(state.layers.cs80, saved.layers.cs80);
    // the tab, before the drum machines, as the other engines get theirs
    const drumWrap = tabsEl.querySelector('.tab[data-engine="drum"]').parentElement;
    const wrap = document.createElement("div"); wrap.className = "tabwrap";
    const b = document.createElement("button"); b.className = "tab"; b.dataset.engine = "cs80";
    b.innerHTML = `${CS80.short}<small>${TAB_SUB.cs80}</small>`;
    b.addEventListener("click", () => {
      state.engine = "cs80";
      const anyOther = Object.keys(ENGINES).some(x => x !== "cs80" && state.layers[x].on);
      if (!anyOther) { for (const x in state.layers) state.layers[x].on = x === "cs80"; }
      renderEngine(); save();
    });
    const pwr = document.createElement("button"); pwr.className = "pwr"; pwr.dataset.engine = "cs80"; pwr.setAttribute("aria-label", "Stack " + CS80.name);
    pwr.addEventListener("click", ev => {
      ev.stopPropagation();
      const L = state.layers.cs80, count = Object.values(state.layers).filter(x => x.on).length;
      if (L.on && count === 1) return;
      L.on = !L.on; if (L.on) state.engine = "cs80";
      renderEngine(); save();
    });
    wrap.append(b, pwr); drumWrap.before(wrap);
    if (saved && saved.engine === "cs80") { state.engine = "cs80"; state.melodic = "cs80"; }
  }

  let cs80Last = null;
  function cs80Voice(midi, id, mix, when) {
    const p = state.params.cs80, f = mtof(midi), t = when ?? ctx.currentTime;
    const out = ctx.createGain(); out.gain.value = 0.0001;
    const lvl = ctx.createGain(); lvl.gain.value = mix;
    out.connect(lvl).connect(fx.input);
    const oscs = [];
    const release = expMap(p.release, 0.05, 6);
    const attack = expMap(p.attack, 0.004, 4);
    // the CS-80's 24 dB filter: opens with the note, swells past the resting point, then settles back
    const filt = nbVF("ladder"); filt.type = "lowpass"; filt.Q.value = 0.7 + p.bright * 2.5;
    const base = expMap(0.18, 140, 1600), peak = Math.min(16000, base * (2 + p.bright * 13));
    const openT = t + Math.max(0.02, attack * 0.8);
    filt.frequency.setValueAtTime(base, t);
    filt.frequency.linearRampToValueAtTime(peak, openT);
    filt.frequency.setTargetAtTime(base * 1.5, openT, 0.5 + p.release * 0.8);
    // portamento: glide up from the last CS-80 note, as the CS-80's does
    const glideT = p.porta > 0.04 && cs80Last && t - cs80Last.t < 2 && Math.abs(cs80Last.f - f) > 1 ? expMap(p.porta, 0.03, 0.5) : 0;
    const from = glideT ? cs80Last.f : f;
    cs80Last = { f, t };
    // the CS-80's vibrato is its own: it fades in after the note settles, never on the attack
    const vib = ctx.createOscillator(); vib.frequency.value = 5.2;
    const vibG = ctx.createGain();
    vibG.gain.setValueAtTime(0, t); vibG.gain.linearRampToValueAtTime(p.vib * 20, t + 0.7);
    vib.connect(vibG); vib.start(t); oscs.push(vib);
    const vco = (type, det, g, mul) => {
      const o = ctx.createOscillator(); o.type = type;
      o.frequency.setValueAtTime(from * mul, t); if (glideT) o.frequency.exponentialRampToValueAtTime(f * mul, t + glideT);
      o.detune.value = det; vibG.connect(o.detune);
      const og = ctx.createGain(); og.gain.value = g;
      o.connect(og).connect(filt); o.start(t); oscs.push(o);
      return o;
    };
    // two saws a few cents apart, plus a square an octave down for the body;
    // cross-modulation: VCO 2's pitch bends VCO 1's — the CS-80's signature growl
    const v1 = vco("sawtooth", -7, 0.24, 1), v2 = vco("sawtooth", 7, 0.24, 1);
    vco("square", 0, 0.1, 0.5);
    const xm = ctx.createGain(); xm.gain.value = p.xmod * f * 0.12;
    v2.connect(xm); xm.connect(v1.frequency);   // VCO 2 itself, not its frequency setting, which has nothing to connect
    filt.connect(out);
    // the CS-80's stereo chorus: two swept delay lines, left against right
    const chAmt = p.chorus < 0.08 ? 0 : 0.75;
    const dry = ctx.createGain(); dry.gain.value = 1 - chAmt * 0.35; filt.connect(dry).connect(out);
    if (chAmt) {
      const merger = ctx.createChannelMerger(2);
      const cl = ctx.createOscillator(); cl.frequency.value = 0.75;
      [[0, 1], [1, -1]].forEach(([ch, sign]) => {
        const d = ctx.createDelay(0.05); d.delayTime.value = 0.006;
        const dp = ctx.createGain(); dp.gain.value = 0.0026 * sign; cl.connect(dp).connect(d.delayTime);
        const wet = ctx.createGain(); wet.gain.value = chAmt; filt.connect(d).connect(wet).connect(merger, 0, ch);
      });
      cl.start(t); oscs.push(cl); merger.connect(out);
    }
    ampEnv(out, t, attack, 0.42);
    nbDrift(oscs, t);
    return {
      midi,
      stop(at) {
        const now = ctx.currentTime, g = out.gain;
        if (at == null) { at = now; g.cancelScheduledValues(now); g.setValueAtTime(Math.max(0.0001, g.value), now); }
        g.setTargetAtTime(0.0001, at, release / 4);
        const end = at + release * 1.6 + 0.1;
        oscs.forEach(o => { try { o.stop(end); } catch (e) {} });
        setTimeout(() => { out.disconnect(); lvl.disconnect(); }, (end - now) * 1000 + 200);
      },
    };
  }
  {
    const mvCs = makeVoice;
    makeVoice = function (midi, id, mix, when) { return id === "cs80" ? cs80Voice(midi, id, mix, when) : mvCs(midi, id, mix, when); };
  }

  // ---------- Blade Runner: the sounds of the movie ----------
  // [name, engine or stack, sliders per engine, { sub, oct, fx, levels }]
  const CS80_PRESETS = [
    ["Love Theme", "cs80", { cs80: { xmod: 0.45, bright: 0.55, vib: 0.5, porta: 0.3, chorus: 0.8, attack: 0.3, release: 0.6 } }, { sub: "Blade Runner love theme · Vangelis", oct: 0, fx: { drive: 0.05, wobble: 0.1, echo: 0.4, space: 0.6 } }],
    ["Memories of Green", "cs80", { cs80: { xmod: 0.3, bright: 0.4, vib: 0.35, porta: 0.15, chorus: 0.9, attack: 0.55, release: 0.75 } }, { sub: "the gentle one · a slow swell", oct: 0, fx: { drive: 0, wobble: 0.05, echo: 0.25, space: 0.7 } }],
    ["Voight-Kampff", ["cs80", "choir"], { cs80: { xmod: 0.55, bright: 0.6, vib: 0.4, porta: 0.2, chorus: 0.7, attack: 0.35, release: 0.55 }, choir: { vowel: 0, breath: 0.35, vib: 0.3, attack: 0.6, release: 0.7 } }, { sub: "the interrogation theme · brass over ghosts", oct: 0, levels: { cs80: 0.85, choir: 0.4 }, fx: { drive: 0.05, wobble: 0.1, echo: 0.35, space: 0.65 } }],
    ["Monolith Brass", "cs80", { cs80: { xmod: 0.6, bright: 0.7, vib: 0.3, porta: 0.1, chorus: 0.5, attack: 0.45, release: 0.55 } }, { sub: "swelling brass · the Taffrail march", oct: -1, fx: { drive: 0.1, wobble: 0.05, echo: 0.2, space: 0.5 } }],
    ["Tubescale", "cs80", { cs80: { xmod: 0.7, bright: 0.8, vib: 0.25, porta: 0.05, chorus: 0.4, attack: 0.08, release: 0.35 } }, { sub: "bright lead · Tyrell's arcade", oct: 0, fx: { drive: 0.15, wobble: 0.05, echo: 0.45, space: 0.4 } }],
    ["Off-World Strings", ["cs80", "juno"], { cs80: { xmod: 0.35, bright: 0.45, vib: 0.45, porta: 0.25, chorus: 0.85, attack: 0.5, release: 0.7 }, juno: { pwm: 0.4, chorus: 0.8, cutoff: 0.45, attack: 0.5, release: 0.7 } }, { sub: "the CS-80 over a Juno · a slow chord bed", oct: 0, levels: { cs80: 0.8, juno: 0.5 }, fx: { drive: 0, wobble: 0.05, echo: 0.3, space: 0.7 } }],
  ];
  const CS80_BASE = NB_PRESETS.length;
  CS80_PRESETS.forEach(p => NB_PRESETS.push(p));
  LIB_CATS.splice(3, 0, ["blade", "Blade Runner"]);
  {
    const chip = document.createElement("button"); chip.className = "chip"; chip.dataset.cat = "blade"; chip.textContent = "Blade Runner";
    chip.addEventListener("click", () => { brCat = "blade"; brSearch.value = ""; renderBrowser(true); });
    const cl = brCats.querySelector('.chip[data-cat="classic"]'); if (cl) cl.after(chip); else brCats.appendChild(chip);
    const ae2 = allEntries;
    allEntries = function () {
      const list = ae2();
      for (const e of list) if (e.id.startsWith("n:")) { const i = Number(e.id.slice(2)); if (i >= CS80_BASE && i < CS80_BASE + CS80_PRESETS.length) { e.cat = "blade"; e.sub = NB_PRESETS[i][3].sub; } }
      return list;
    };
  }

  // (245) a Blade Runner sound applied from the browser keeps its own shelf highlighted
  {
    const apB = applyPreset;
    applyPreset = function (i) { apB(i); if (i >= CS80_BASE && i < CS80_BASE + CS80_PRESETS.length) state.cur = { id: "n:" + i, cat: "blade" }; };
  }
