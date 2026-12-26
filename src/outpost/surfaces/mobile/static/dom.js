// Build and format page content. Every string becomes a text node or an
// attribute value, never markup, so task text cannot run.

const SVG = 'http://www.w3.org/2000/svg'
const ICONS = {
  back: 'M15 5l-7 7 7 7',
  clock: 'M12 3a9 9 0 1 0 .01 0M12 7v5l3 2',
  file: 'M5 3h9l5 5v13H5ZM14 3v6h5',
  out: 'M6 18 18 6M6 6h12v12',
  plus: 'M12 5v14M5 12h14',
  repo: 'M4 19V5q0-2 2-2h13v14H6a2 2 0 0 0 0 4h13v-4M9 7v5',
  up: 'M12 16V3m-6 6 6-6 6 6M4 15v5h16v-5',
}

export const $ = id => document.getElementById(id)

export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag)
  for (const [name, value] of Object.entries(attributes)) {
    if (name === 'onclick') node.addEventListener('click', value)
    else if (value === true) node.setAttribute(name, '')
    else if (value !== false && value != null) node.setAttribute(name, value)
  }
  node.append(...children.filter(child => child != null))
  return node
}

export function icon(name) {
  const svg = document.createElementNS(SVG, 'svg')
  const path = document.createElementNS(SVG, 'path')
  const drawing = {
    'aria-hidden': 'true', viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
    'stroke-width': '1.7', 'stroke-linejoin': 'round', 'stroke-linecap': 'round',
  }
  for (const [key, value] of Object.entries(drawing)) svg.setAttribute(key, value)
  path.setAttribute('d', ICONS[name])
  svg.append(path)
  return svg
}

// Change only what differs, so polling keeps focus, selection and scroll.
export function text(node, value) {
  if (node.textContent !== value) node.textContent = value
}

const pad = value => String(value).padStart(2, '0')

export function clock(seconds) {
  const whole = Math.floor(seconds)
  const [hours, rest] = [Math.floor(whole / 3600), whole % 3600]
  const minutes = pad(Math.floor(rest / 60)) + ':' + pad(rest % 60)
  return hours ? hours + ':' + minutes : minutes
}

export const span = seconds => seconds % 60 ? clock(seconds) : seconds / 60 + ' min'
export const money = cents => '$' + (cents / 100).toFixed(2)
export const limitMoney = cents => money(cents).replace(/\.00$/, '')
export const utc = at => new Date(at * 1000).toISOString()

export function bytes(size) {
  if (size < 1024) return size + ' B'
  return size < 1048576 ? (size / 1024).toFixed(1) + ' KiB' : (size / 1048576).toFixed(1) + ' MiB'
}
