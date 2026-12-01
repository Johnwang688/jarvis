// Named setups for <rust-anim preset="...">.
//
// A preset fills in the animation name, params and colours. Anything set
// directly on the element wins, so `color-a` / `color-b` recolour a preset and
// any param attribute overrides that one value.
//
// Add your own here, or at runtime with registerPreset(name, def).

export const PRESETS = {
  swarm: {
    label: 'Swarm',
    name: 'orb',
    params: {
      speed: 1.8,
      drift: 1.75,
      wander: 0,
      turbulence: 5,
      interact: 4,
      scale: 0.62,
      brightness: 1.5,
      count: 100,
      rings: 5,
      thread: 0,
    },
    colors: ['#cce3ff', '#5585ff'],
  },
};

export function registerPreset(key, def) {
  PRESETS[key] = { name: 'orb', params: {}, ...def };
}
