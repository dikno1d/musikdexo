if (typeof File === 'undefined') {
  global.File = class File extends Blob {
    constructor(parts, name, options = {}) {
      super(parts, options)
      this.name = name
      this.lastModified = options.lastModified || Date.now()
    }
  }
}

const { app, BrowserWindow, ipcMain, dialog, protocol, nativeTheme, globalShortcut } = require('electron')
const path = require('path')
const ytSearch = require('yt-search')
const fs = require('fs')
const cp = require('child_process')
const { Readable } = require('stream')
const ytdl = require('@distube/ytdl-core')
const { getNativeThumbarIcon } = require('./thumbarIcons')

function getBinPath(binaryName) {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, 'resources', 'bin', binaryName)
  }
  return path.join(__dirname, '../../resources/bin', binaryName)
}
function getFfmpegPath() {
  if (app.isPackaged) {
    return path.join(process.resourcesPath, 'app.asar.unpacked', 'node_modules', '@ffmpeg-installer', 'win32-x64', 'ffmpeg.exe')
  }
  return path.join(__dirname, '../../node_modules/@ffmpeg-installer/win32-x64/ffmpeg.exe')
}

const YTDLP = getBinPath('yt-dlp.exe')
const FFMPEG = getFfmpegPath()

const YTDLP_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
const YTDLP_IOS_UA = 'com.google.ios.youtube/19.29.1 (iPhone16,2; U; CPU iOS 17_5_1 like Mac OS X; en_US)'

function ytdlpBaseArgs() {
  return [
    '--extractor-args', 'youtube:player_client=ios,android,web_music',
    '--add-header', 'Accept-Language:en-US,en;q=0.9',
    '--user-agent', YTDLP_IOS_UA,
    '--no-check-certificates',
    '--no-warnings',
    '--extractor-retries', '3',
    '--file-access-retries', '3'
  ]
}

function updateYtDlp() {
  cp.execFile(YTDLP, ['-U'], { windowsHide: true, timeout: 30000 }, (error, stdout, stderr) => {
    if (!error) {
      console.log('[yt-dlp] updated:', stdout.trim())
    } else {
      console.warn('[yt-dlp] update check failed:', (stderr || error.message).trim())
    }
  })
}

function ytdlpExec(args) {
  return new Promise((resolve, reject) => {
    cp.execFile(YTDLP, args, { windowsHide: true, maxBuffer: 10 * 1024 * 1024 }, (error, stdout, stderr) => {
      if (error) {
        reject(new Error(stderr.trim() || error.message))
      } else {
        resolve(stdout.trim())
      }
    })
  })
}

function ytdlpStream(args) {
  return cp.spawn(YTDLP, args, { windowsHide: true }).stdout
}

const ytdlAgent = ytdl.createAgent([
  { name: 'GPS', value: '1', domain: '.youtube.com' },
  { name: 'VISITOR_INFO1_LIVE', value: 'ST1q9Jv_gft', domain: '.youtube.com' },
  { name: 'PREF', value: 'tz=America/New_York&f6=40000000', domain: '.youtube.com' }
])

async function getStreamUrl(videoId) {
  try {
    const url = `https://www.youtube.com/watch?v=${videoId}`
    const args = [...ytdlpBaseArgs(), '-f', 'ba/bestaudio/ba*', '-g', url]
    const out = await ytdlpExec(args)
    if (out && out.startsWith('http')) return out.split('\n')[0]
  } catch (e) {
    console.warn('yt-dlp stream resolve failed, trying fallback:', e.message?.slice(0, 80))
  }
  try {
    const videoUrl = `https://www.youtube.com/watch?v=${videoId}`
    const info = await ytdl.getInfo(videoUrl, {
      agent: ytdlAgent,
      requestOptions: {
        headers: {
          'User-Agent': YTDLP_UA,
          'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
          'Accept-Language': 'en-US,en;q=0.5',
          'Origin': 'https://www.youtube.com',
          'Referer': 'https://www.youtube.com/'
        }
      }
    })
    const audioFormats = ytdl.filterFormats(info.formats, 'audioonly')
    if (audioFormats && audioFormats.length > 0) {
      audioFormats.sort((a, b) => (b.audioBitrate || 0) - (a.audioBitrate || 0))
      return audioFormats[0].url
    }
    const anyAudio = info.formats.find(f => f.hasAudio && f.url)
    if (anyAudio) return anyAudio.url
    console.error('fallback: no audio formats found for', videoId)
    return null
  } catch (e) {
    console.error('fallback stream resolve failed:', e.message?.slice(0, 80))
    return null
  }
}

let mainWindow
const isDev = !app.isPackaged
const settingsPath = path.join(app.getPath('userData'), 'settings.json')

if (process.platform === 'win32') {
  app.setAppUserModelId('com.musikdexo.desktopapp.v1')
}
app.disableHardwareAcceleration()
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required')

function getSettings() {
  try { if (fs.existsSync(settingsPath)) return JSON.parse(fs.readFileSync(settingsPath, 'utf8')) } catch {}
  return { downloadFolder: '' }
}
function saveSettings(s) { try { fs.writeFileSync(settingsPath, JSON.stringify(s, null, 2)) } catch {} }

function getDownloadFolder() {
  const s = getSettings()
  if (s.downloadFolder && fs.existsSync(s.downloadFolder)) return s.downloadFolder
  const def = path.join(app.getPath('music'), 'MusikDexo')
  if (!fs.existsSync(def)) fs.mkdirSync(def, { recursive: true })
  return def
}



let thumbarState = { isPlaying: false, isAdded: false }

function updateTaskbarThumbar(mainWindow, isPlaying = false, isAdded = false) {
  thumbarState = { isPlaying, isAdded }
  if (process.platform !== 'win32' || !mainWindow || mainWindow.isDestroyed()) return
  try {
    const success = mainWindow.setThumbarButtons([
      {
        tooltip: isAdded ? 'Remove from Your Library' : 'Add to Your Library',
        icon: getNativeThumbarIcon(app, isAdded ? 'added' : 'add'),
        click: () => mainWindow.webContents.send('thumbar-toggle-library')
      },
      {
        tooltip: 'Previous',
        icon: getNativeThumbarIcon(app, 'prev'),
        click: () => mainWindow.webContents.send('thumbar-prev')
      },
      {
        tooltip: isPlaying ? 'Pause' : 'Play',
        icon: getNativeThumbarIcon(app, isPlaying ? 'pause' : 'play'),
        click: () => mainWindow.webContents.send('thumbar-play-pause')
      },
      {
        tooltip: 'Next',
        icon: getNativeThumbarIcon(app, 'next'),
        click: () => mainWindow.webContents.send('thumbar-next')
      }
    ])

    if (!success) {
      console.warn('[MusikDexo]: Failed to register Windows Taskbar buttons.')
    }
  } catch (err) {
    console.error('[MusikDexo Error]: Taskbar button update failed:', err)
  }
}

function getIconPath() {
  if (process.platform === 'win32') {
    return app.isPackaged
      ? path.join(process.resourcesPath, 'resources', 'icon.ico')
      : path.join(__dirname, '../../resources/icon.ico')
  }
  return path.join(__dirname, '../../resources/icons/icon.png')
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1200, height: 800, minWidth: 900, minHeight: 600,
    frame: false,
    show: false,
    backgroundColor: '#0a0a0f',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false,
      autoplayPolicy: 'no-user-gesture-required',
      backgroundThrottling: false,
      spellcheck: false
    },
    icon: getIconPath()
  })
  if (process.platform === 'win32') {
    mainWindow.setIcon(getIconPath())
  }
  nativeTheme.themeSource = 'dark'
  mainWindow.once('ready-to-show', () => { mainWindow.show(); updateTaskbarThumbar(mainWindow, thumbarState.isPlaying, thumbarState.isAdded) })
  if (process.platform === 'win32') {
    mainWindow.on('show', () => updateTaskbarThumbar(mainWindow, thumbarState.isPlaying, thumbarState.isAdded))
    mainWindow.on('restore', () => updateTaskbarThumbar(mainWindow, thumbarState.isPlaying, thumbarState.isAdded))
    mainWindow.on('focus', () => updateTaskbarThumbar(mainWindow, thumbarState.isPlaying, thumbarState.isAdded))
  }
  if (isDev) { mainWindow.loadURL('http://localhost:5173'); mainWindow.webContents.openDevTools() }
  else { mainWindow.loadFile(path.join(__dirname, '../../dist/index.html')) }

  globalShortcut.register('MediaPlayPause', () => mainWindow?.webContents.send('media-action', 'toggle'))
  globalShortcut.register('MediaNextTrack', () => mainWindow?.webContents.send('media-action', 'next'))
  globalShortcut.register('MediaPreviousTrack', () => mainWindow?.webContents.send('media-action', 'prev'))
}

protocol.registerSchemesAsPrivileged([
  { scheme: 'yt-audio', privileges: { standard: true, secure: true, stream: true, corsEnabled: false, bypassCSP: true, supportFetchAPI: true } },
  { scheme: 'local-audio', privileges: { stream: true, corsEnabled: false, supportFetchAPI: true } },
  { scheme: 'local-cover', privileges: { corsEnabled: false, supportFetchAPI: true } }
])

app.whenReady().then(() => {
  updateYtDlp()
  let audioUrlCache = {}

  protocol.handle('yt-audio', async (request) => {
    const id = request.url.replace('yt-audio://', '').replace(/[?#].*$/, '').split('/')[0]
    if (!id) return new Response(null, { status: 400 })
    try {
      if (!audioUrlCache[id]) audioUrlCache[id] = await getStreamUrl(id)
      const streamUrl = audioUrlCache[id]
      if (!streamUrl) return new Response('No stream URL', { status: 502 })
      const headers = {
        'User-Agent': YTDLP_UA,
        Referer: 'https://www.youtube.com/',
        Origin: 'https://www.youtube.com'
      }
      const range = request.headers.get('range')
      if (range) headers['Range'] = range
      const resp = await require('electron').net.fetch(streamUrl, { headers })
      return resp
    } catch (e) {
      console.error('yt-audio error:', e)
      delete audioUrlCache[id]
      return new Response(e.message, { status: 500 })
    }
  })

  protocol.handle('local-audio', (request) => {
    try {
      const fp = decodeURIComponent(request.url.slice('local-audio://'.length))
      const stat = fs.statSync(fp)
      const fileSize = stat.size
      const range = request.headers.get('range')
      if (range) {
        const parts = range.replace(/bytes=/, '').split('-')
        const start = parseInt(parts[0], 10)
        const end = parts[1] ? parseInt(parts[1], 10) : fileSize - 1
        const stream = fs.createReadStream(fp, { start, end })
        return new Response(Readable.toWeb(stream), {
          status: 206,
          headers: {
            'Content-Range': `bytes ${start}-${end}/${fileSize}`,
            'Content-Type': 'audio/mpeg',
            'Content-Length': (end - start + 1).toString()
          }
        })
      }
      return new Response(Readable.toWeb(fs.createReadStream(fp)), {
        headers: {
          'Content-Type': 'audio/mpeg',
          'Content-Length': fileSize.toString()
        }
      })
    } catch { return new Response(null, { status: 404 }) }
  })

  protocol.handle('local-cover', async (request) => {
    try {
      const fp = decodeURIComponent(request.url.slice('local-cover://'.length))
      const nodeId3 = require('node-id3')
      const tags = nodeId3.read(fp)
      const buf = tags?.APIC?.imageBuffer || tags?.image?.imageBuffer
      const mime = tags?.APIC?.mime || tags?.image?.mime || 'image/jpeg'
      if (buf) return new Response(buf, { headers: { 'Content-Type': mime } })
    } catch {}
    return new Response(null, { status: 404 })
  })

  createWindow()
})

app.on('will-quit', () => { globalShortcut.unregisterAll() })
app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit() })
app.on('activate', () => { if (BrowserWindow.getAllWindows().length === 0) createWindow() })

ipcMain.on('update-playback-state', (_e, { isPlaying, isAdded, isLiked }) => {
  updateTaskbarThumbar(mainWindow, !!isPlaying, !!(isAdded ?? isLiked))
})

ipcMain.handle('window-minimize', () => mainWindow?.minimize())
ipcMain.handle('window-maximize', () => {
  if (mainWindow?.isMaximized()) mainWindow.unmaximize()
  else mainWindow?.maximize()
})
ipcMain.handle('window-close', () => mainWindow?.close())

function coreTitle(title) {
  return title.toLowerCase()
    .replace(/\(.*?\)/g, '').replace(/\[.*?\]/g, '')
    .replace(/\s*[|•–—].*$/, '')
    .replace(/\s*-\s*(?!.*\S{20})[^-]*$/, '')
    .replace(/[^a-z0-9\s]/g, '').trim().substring(0, 40)
}
function dedupByCore(videos) {
  const seen = new Set()
  return videos.filter(v => {
    const key = coreTitle(v.title || '')
    if (!key || seen.has(key)) return false
    seen.add(key)
    return true
  })
}
function lightFilter(v) {
  const dur = v.duration?.seconds || 0
  if (dur < 20 || dur > 600) return false
  const t = v.title || ''
  const ch = (v.author?.name || '').toLowerCase()
  if (t.length > 80) return false
  if (/\d+\/\d+/.test(t)) return false
  const skip = ['jukebox','audio jukebox','melodies']
  for (const w of skip) { if (t.toLowerCase().includes(w)) return false }
  if (hasNonMusicContent(v)) return false
  return true
}
function strictFilter(v) {
  const dur = v.duration?.seconds || 0
  if (dur < 60 || dur > 600) return false
  const t = (v.title || '').toLowerCase()
  const skip = ['cover','remix','instrumental','flute','version','mashup','tribute','jukebox','acoustic','piano','lullaby','meditation','relaxing','soulful','melodies','audio jukebox','8d','sped up','slowed','reverb','nightcore','lyrics','lyric','karaoke','reaction','review','loop','4k','hd','10 hours']
  for (const w of skip) { if (t.includes(w)) return false }
  if (t.length > 60) return false
  if (/\d+\/\d+/.test(t)) return false
  return true
}

function cleanArtist(artist) {
  if (!artist || artist === 'Unknown') return ''
  return artist.replace(/ - Topic$| VEVO$| Official$/i, '').trim()
}

function sanitizeMusicQuery(query) {
  if (!query.toLowerCase().includes('song') && !query.toLowerCase().includes('audio')) {
    return `${query} song official audio`;
  }
  return query;
}

const nonMusicKeywords = ['full episode', 'countdown', 'tv show', 'interview', 'podcast', 'clips', 'season', 'episode', 'compilation', 'funny moments']

function hasNonMusicContent(v) {
  const text = ((v.title || '') + ' ' + (v.author?.name || '')).toLowerCase()
  for (const kw of nonMusicKeywords) { if (text.includes(kw)) return true }
  return false
}

const toSong = (v) => ({
  id: v.videoId, title: v.title, artist: v.author?.name || 'Unknown',
  duration: v.duration?.seconds || 0, durationStr: v.duration?.toString() || '0:00',
  thumbnail: v.thumbnail || `https://i.ytimg.com/vi/${v.videoId}/hqdefault.jpg`, url: v.url
})

function normalizeTitle(title) {
  return (title || '').toLowerCase()
    .replace(/\(official\s*(music\s*)?video\)/gi, '')
    .replace(/\(official\s*lyric\s*video\)/gi, '')
    .replace(/\(lyric\s*video\)/gi, '')
    .replace(/\(audio\)/gi, '')
    .replace(/\(visualizer\)/gi, '')
    .replace(/\[official\s*(music\s*)?video\]/gi, '')
    .replace(/\[4k\]|\[hq\]|\[hd\]/gi, '')
    .replace(/\s*\(.*?(?:remix|cover|version|mix|edit|live|feat|ft\.?).*?\)/gi, '')
    .replace(/\s*\[.*?(?:remix|cover|version|mix|edit|live).*?\]/gi, '')
    .replace(/[^a-z0-9\s]/g, '')
    .replace(/\s+/g, ' ')
    .trim()
}

const forbiddenTerms = ['cover', 'karaoke', 'instrumental', '10 hours', 'slowed', 'reverb', 'reaction', 'review', 'tutorial', 'type beat', 'lullaby', 'meditation', 'relaxing', 'soulful', 'melodies', '8d', 'sped up', 'nightcore', 'lyrics', 'lyric', 'loop', 'jukebox', 'audio jukebox', 'flute', 'acoustic', 'piano', 'mashup', 'tribute', 'full episode', 'countdown', 'tv show', 'interview', 'podcast', 'clips', 'compilation', 'funny moments']

function hasForbiddenTerms(title) {
  const t = (title || '').toLowerCase()
  for (const term of forbiddenTerms) { if (t.includes(term)) return true }
  return false
}

function getBaseTitle(title) { return normalizeTitle(title) }

function getArtistName(video) {
  const name = video.author?.name || ''
  return cleanArtist(name).toLowerCase()
}

function filterAndDiversify(videos, song, playedSet, favArtists) {
  const currentBase = getBaseTitle(song.title)
  const currentArtist = cleanArtist(song.artist || '').toLowerCase()

  const currentWords = getBaseTitle(song.title).split(/\s+/).filter(Boolean)
  const overlapFilter = currentWords.length < 3 ? () => true : (v) => {
    const vWords = getBaseTitle(v.title || '').split(/\s+/).filter(Boolean)
    if (vWords.length === 0) return true
    const matchCount = currentWords.filter(w => vWords.includes(w)).length
    return (matchCount / Math.max(currentWords.length, vWords.length)) < 0.6
  }

  let filtered = (videos || [])
    .filter(v => v.videoId && v.videoId !== song.id)
    .filter(v => !playedSet.has(v.videoId))
    .filter(v => getBaseTitle(v.title) !== currentBase)
    .filter(v => !hasForbiddenTerms(v.title))
    .filter(v => !hasNonMusicContent(v))
    .filter(v => {
      const vArtist = getArtistName(v)
      return vArtist !== currentArtist
    })
    .filter(v => {
      const dur = v.duration?.seconds || 0
      return dur >= 60 && dur <= 600
    })
    .filter(overlapFilter)

  const seenTitles = new Set()
  const deduped = []
  for (const v of filtered) {
    const key = getBaseTitle(v.title)
    if (!key || seenTitles.has(key)) continue
    seenTitles.add(key)
    deduped.push(v)
  }

  const artistGroups = {}
  for (const v of deduped) {
    const a = getArtistName(v) || 'unknown'
    if (!artistGroups[a]) artistGroups[a] = []
    artistGroups[a].push(v)
  }

  const artistNames = shuffle(Object.keys(artistGroups))
  const varied = []
  let idx = 0
  let remaining = true
  while (remaining) {
    remaining = false
    for (const artistName of artistNames) {
      const group = artistGroups[artistName]
      if (group && idx < group.length) {
        varied.push(group[idx])
        remaining = true
      }
    }
    idx++
  }

  if (favArtists && favArtists.length > 0) {
    const favSet = new Set(favArtists.map(a => a.toLowerCase().trim()))
    varied.sort((a, b) => {
      const aFav = favSet.has(getArtistName(a)) ? -1 : 1
      const bFav = favSet.has(getArtistName(b)) ? -1 : 1
      return aFav - bFav
    })
  }

  return varied
}

ipcMain.handle('search-music', async (_e, query) => {
  try {
    const r = await ytSearch(sanitizeMusicQuery(query))
    return dedupByCore((r.videos || []).filter(lightFilter)).slice(0, 30).map(toSong)
  } catch (e) { console.error('search error:', e); return [] }
})

function shuffle(arr) {
  for (let i = arr.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [arr[i], arr[j]] = [arr[j], arr[i]]
  }
  return arr
}

ipcMain.handle('get-popular', async () => {
  try {
    const queries = ['trending music', 'popular songs', 'top hits']
    const all = []
    for (const q of queries) {
      try {
        const r = await ytSearch(q)
        all.push(...(r.videos || []))
      } catch {}
    }
    return shuffle(dedupByCore(all.filter(lightFilter))).slice(0, 30).map(toSong)
  } catch (e) { console.error('popular error:', e); return [] }
})

const activeDownloads = new Map()

ipcMain.handle('download-mp3', async (event, videoId) => {
  const folder = getDownloadFolder()
  try {
    event.sender.send('download-progress', { videoId, progress: 0, status: 'fetching info' })

    const json = await ytdlpExec([
      ...ytdlpBaseArgs(), '--dump-json',
      `https://www.youtube.com/watch?v=${videoId}`
    ])
    const info = JSON.parse(json)
    const title = info.title
    const safe = title.replace(/[<>:"/\\|?*]/g, '_').substring(0, 200)
    const outFile = path.join(folder, safe + '.mp3')

    if (fs.existsSync(outFile)) {
      event.sender.send('download-progress', { videoId, progress: 100, status: 'complete', path: outFile })
      return { success: true, path: outFile, existed: true }
    }

    activeDownloads.set(videoId, { cancelled: false })
    event.sender.send('download-progress', { videoId, progress: 5, status: 'downloading' })

    await new Promise((resolve, reject) => {
      const proc = cp.spawn(YTDLP, [
        ...ytdlpBaseArgs(),
        '-x', '--audio-format', 'mp3', '--audio-quality', '0',
        '--embed-thumbnail', '--add-metadata',
        '--ffmpeg-location', path.dirname(FFMPEG),
        '-o', outFile,
        `https://www.youtube.com/watch?v=${videoId}`
      ], { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })

      let stderr = ''
      proc.stderr.on('data', (d) => {
        stderr += d.toString()
        const m = d.toString().match(/(\d+\.?\d*)%/)
        if (m) {
          const pct = Math.max(5, Math.round(parseFloat(m[1]) * 0.9))
          event.sender.send('download-progress', { videoId, progress: pct, status: 'downloading' })
        }
      })
      proc.stdout.on('data', () => {})
      proc.on('close', (code) => {
        if (code === 0) resolve()
        else reject(new Error(stderr.trim() || `exit code ${code}`))
      })
      proc.on('error', reject)
    })

    activeDownloads.delete(videoId)
    event.sender.send('download-progress', { videoId, progress: 100, status: 'complete', path: outFile })
    return { success: true, path: outFile }
  } catch (err) {
    console.error('Download error:', err)
    activeDownloads.delete(videoId)
    event.sender.send('download-progress', { videoId, progress: 0, status: 'error', error: err.message })
    return { success: false, error: err.message }
  }
})

ipcMain.handle('cancel-download', () => {}) 
ipcMain.handle('get-download-folder', () => getDownloadFolder())

ipcMain.handle('select-download-folder', async () => {
  const r = await dialog.showOpenDialog(mainWindow, { properties: ['openDirectory'], title: 'Select Download Folder' })
  if (!r.canceled && r.filePaths.length > 0) {
    const s = getSettings(); s.downloadFolder = r.filePaths[0]; saveSettings(s)
    return r.filePaths[0]
  }
  return null
})

ipcMain.handle('get-similar', async (_e, song, playedIds = [], favArtists = []) => {
  try {
    const artist = cleanArtist(song.artist || '')
    const playedSet = new Set(playedIds || [])
    let allResults = []

    const queries = []
    if (artist) {
      queries.push(`${artist} radio mix`)
      queries.push(`${artist} type music`)
      queries.push(`${artist} related songs`)
    }
    queries.push('top hits popular')
    queries.push('trending songs this week')

    const seenQueries = new Set()
    for (const query of queries) {
      const key = query.toLowerCase().trim()
      if (seenQueries.has(key)) continue
      seenQueries.add(key)
      try {
        const r = await ytSearch(sanitizeMusicQuery(query))
        if (r && r.videos) allResults.push(...r.videos)
      } catch {}
      if (allResults.length >= 50) break
    }

    const varied = filterAndDiversify(allResults, song, playedSet, favArtists)
    const limit = playedSet.size > 50 ? 20 : 10
    return varied.slice(0, limit).map(toSong)
  } catch (e) { console.error('get-similar error:', e); return [] }
})

ipcMain.handle('get-radio-mix', async (_e, videoId, songTitle, songArtist) => {
  try {
    let allResults = []

    try {
      const r = await ytSearch({ listId: `RD${videoId}` })
      if (r && r.videos && r.videos.length > 0) allResults = r.videos.filter(v => !hasNonMusicContent(v))
    } catch {}

    if (allResults.length < 15) {
      const artist = cleanArtist(songArtist || '')
      const queries = []
      if (artist) queries.push(`${artist} radio mix`)
      if (songTitle) {
        const t = songTitle.replace(/\(.*?\)/g, '').replace(/\[.*?\]/g, '').trim()
        if (t) queries.push(`${t} mix`)
      }
      queries.push('top hits popular')
      queries.push('trending songs this week')

      const seenQ = new Set()
      for (const query of queries) {
        const key = query.toLowerCase().trim()
        if (seenQ.has(key)) continue
        seenQ.add(key)
        try {
          const r = await ytSearch(sanitizeMusicQuery(query))
          if (r && r.videos) allResults.push(...r.videos)
        } catch {}
        if (allResults.length >= 50) break
      }
    }

    const song = { id: videoId, title: songTitle || '', artist: songArtist || '' }
    const varied = filterAndDiversify(allResults, song, new Set(), [])
    return varied.slice(0, 20).map(toSong)
  } catch (e) { console.error('get-radio-mix error:', e); return [] }
})

ipcMain.handle('get-audio-url', async (_e, videoId) => {
  try { return await getStreamUrl(videoId) } catch { return null }
})

ipcMain.handle('get-offline-songs', async () => {
  const folder = getDownloadFolder()
  if (!fs.existsSync(folder)) return []
  try {
    const nodeId3 = require('node-id3')
    return fs.readdirSync(folder).filter(f => f.endsWith('.mp3')).map(file => {
      const fp = path.join(folder, file)
      try {
        const stat = fs.statSync(fp)
        const tags = nodeId3.read(fp)
        return {
          id: file, title: tags?.title || file.replace('.mp3', ''),
          artist: tags?.artist || 'Unknown', path: fp,
          size: stat.size, hasCover: !!(tags?.APIC?.imageBuffer || tags?.image?.imageBuffer)
        }
      } catch {
        return { id: file, title: file.replace('.mp3', ''), artist: 'Unknown', path: fp, size: 0, hasCover: false }
      }
    })
  } catch { return [] }
})
