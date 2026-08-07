const sharp = require('sharp')
const pngToIco = require('png-to-ico').default
const fs = require('fs')
const path = require('path')

const pngPath = path.join(__dirname, '../resources/icons/icon.png')
const targetIco = path.join(__dirname, '../resources/icon.ico')
const buildIco = path.join(__dirname, '../build/icon.ico')
const iconsFolderIco = path.join(__dirname, '../resources/icons/icon.ico')

if (!fs.existsSync(path.dirname(buildIco))) {
  fs.mkdirSync(path.dirname(buildIco), { recursive: true })
}

if (!fs.existsSync(pngPath)) {
  console.error('[MusikDexo Build]: Missing source PNG logo at:', pngPath)
  process.exit(1)
}

async function build() {
  console.log('[MusikDexo Build]: Converting PNG app logo into Windows multi-resolution ICO...')

  const meta = await sharp(pngPath).metadata()
  const size = Math.min(meta.width, meta.height)
  const left = Math.floor((meta.width - size) / 2)
  const top = Math.floor((meta.height - size) / 2)

  const sizes = [256, 128, 64, 48, 32, 16]
  const bufs = []
  for (const s of sizes) {
    bufs.push(await sharp(pngPath)
      .extract({ left, top, width: size, height: size })
      .resize(s, s)
      .png()
      .toBuffer())
  }

  const ico = await pngToIco(bufs)
  fs.writeFileSync(targetIco, ico)
  fs.writeFileSync(buildIco, ico)
  fs.writeFileSync(iconsFolderIco, ico)
  console.log('[MusikDexo Build]: Generated resources/icon.ico, resources/icons/icon.ico and build/icon.ico (' + sizes.join(',') + ')')
}

build().catch(err => {
  console.error('[MusikDexo Build Error]:', err)
  process.exit(1)
})
