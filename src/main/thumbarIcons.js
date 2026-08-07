const { nativeImage } = require('electron')
const fs = require('fs')
const path = require('path')

// Embedded high-DPI Base64 PNGs for exact Spotify-style Taskbar controls (20x20px transparent)
const ICONS = {
  // Plus icon (+) inside circle
  add: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAABGklEQVQ4jdWUS27CQBBEvQAEJwMM9kVAOQxwhqxCJMgx+IWwAidngCyyRA91KEeWGf9YkZZaGo9ryt015fa8fxtAAwiBCfCmHAMBUK9K1gO+uMYJWCptbREB3bJkT8AZeBdxLfGuBvSBrTDDIjJfwBegmYNrAlNhu3mafQKbNBnwbJnaawEfav9WU12Ahe9496uhYz/Qmb6L0G7zmNSsBGEd+AZGLkKzxSLVZny7P8r4+a99YAXMXYTzZBUVCNfALKvlk0vge1sOJHCvAmGYdSb+WiTTlrXNDjhk/opmUpl1WmBsI3sVtp2Fi8FDAbfpQaAuQlVmmEEuWeJgR60g0VdKW1vsCyvzbkmtGhsEI1nK0tY2MKqNr4eKC8kBEXvJcMxyAAAAAElFTkSuQmCC',
  // Checkmark icon (✓) inside circle (Added/Liked state)
  added: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAABTklEQVQ4jdWUzUrDUBCFs2hKxWfoQhDX6la3RdPUbnwFdxYfpvUxVLA+hlaNguDfQlx1ZV0ouCifDJ7AJb25sTsdGLg3OXMyPycTRf/WgDrQBQ6BM/kA2AHieclS4JkfmwAXcjubPQLJb8kOgClwLeKa864GdIBMmF4VWVvAI6ARwDWAY2GTUM+egKsQmYNfAG5U/mxPNQCzdgXRrgZU14DMOj6gTfPN7ZkHkwBfwJ0IY+Ad6PvA9tVz574HLDn3TeADeAGazvMRMPQRDk0aOi8q+BVYBtYkmTGwUoi7BE7LSp7kDQZawKdIx2rHaiEmDpWcNzh1nuWklu1GYJCpjzCWBDJXNsC6eYlsboGH0l9RU5xKtCFhG9mJsFtluBzcEzArLgJV0VVmhtkPkjmB2yoFNX0kt7PZfWVm0SypZWOLoC9JmdvZFsZ86+tP2Td2Txuyx5M0lAAAAABJRU5ErkJggg==',
  // Previous track |◄
  prev: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAAc0lEQVQ4je3TvQ3CQAyG4eugipQmIzBPlAGY5dZgjZsjY6SjZIAnDUgoBeTnTkpxb2vrlS1/DqFSBFzR5hQmTH96bujXCkf4Ub/jhXhIiO49/Ye4W4gBzy/ZPiEaPBaiEwmzr1zsKEdjk3IH+5L19SphCzPnkgm/Em8hvQAAAABJRU5ErkJggg==',
  // Play triangle ►
  play: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAAYklEQVQ4je3TwQ2AIAxG4SbOgCemkBNTuZP7MApxAnjExN41+fXEN8BLaIvZ9BkgApsymIAGHEBQBV0FdmBRBV0BsjJ46fcYVlXQna/GwI/BrnxyUS2lqs6mKQ87Sr/eZE8NVUUd/B2niQIAAAAASUVORK5CYII=',
  // Pause bars ❚❚
  pause: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAAVUlEQVQ4je2TOQrAMAwE9ST7Xc5/jB8rJhgfqAgkKEmnKafYYtkVCX4DOIAKJOPydMUTqAyqcT2so57ARTOuLRmB9+wGo0NezEa/Hna5uF5yXy+Qp5zvgw++/QH9HwAAAABJRU5ErkJggg==',
  // Next track ►|
  next: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABQAAAAUCAYAAACNiR0NAAAACXBIWXMAAAsTAAALEwEAmpwYAAAAc0lEQVQ4je2TIQ6AMBAEDwUWjec91XyCL/AeHLj+gWeArqsdUlFJuCaXgOjozSSX3ROpfALQA5027IDxJXMBu1a4ABGYgeYhkzhKhBkPDJbCRAAmS2FmTWX8UhgsT/ZWpUTL2TjFsE9gUwkLXq9VhStSyg3behA76jpI4QAAAABJRU5ErkJggg=='
}

/**
 * Resolve a Spotify-style Taskbar thumbnail icon as an Electron NativeImage.
 * 1. Prefers a physical PNG shipped UNPACKED (outside app.asar) via extraResources.
 *    In production the icons live at <resources>/icons (see package.json extraResources).
 *    This is required because Windows setThumbarButtons cannot read files inside app.asar.
 * 2. Falls back to the embedded Base64 PNG above (guarantees 100% uptime, no missing asset errors).
 */
function getNativeThumbarIcon(app, iconName) {
  if (!ICONS[iconName]) return nativeImage.createEmpty()

  // 1. Try loading from the physical, unpacked folder outside app.asar
  const iconFileName = `${iconName}.png`
  const physicalPath = app.isPackaged
    ? path.join(process.resourcesPath, 'icons', iconFileName)
    : path.join(__dirname, '../../resources/icons', iconFileName)

  if (fs.existsSync(physicalPath)) {
    const img = nativeImage.createFromPath(physicalPath)
    if (!img.isEmpty()) return img
  } else {
    console.warn(`[MusikDexo Warning]: Taskbar icon missing at path: ${physicalPath}`)
  }

  // 2. Production Fallback: load embedded buffer (never missing, always crisp)
  return createFallbackIcon(iconName)
}

// Fallback embedded decode to ensure 100% production uptime without missing file errors
function createFallbackIcon(iconName) {
  const dataUrl = ICONS[iconName]
  if (dataUrl && !dataUrl.includes('PLACEHOLDER')) {
    const img = nativeImage.createFromDataURL(dataUrl)
    if (!img.isEmpty()) return img
  }

  // Safe default fallback
  return nativeImage.createEmpty()
}

module.exports = { getNativeThumbarIcon }
