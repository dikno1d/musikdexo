import React, { useState, useRef, useCallback, useEffect } from 'react'
import logoUrl from '../assets/logo.png'

const S = {
  search: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/></svg>,
  music: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>,

  play: () => <svg viewBox="0 0 24 24" fill="currentColor"><polygon points="5,3 19,12 5,21"/></svg>,
  pause: () => <svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>,
  sb: () => <svg viewBox="0 0 24 24" fill="currentColor"><polygon points="19,20 9,12 19,4"/><line x1="5" y1="19" x2="5" y2="5" stroke="currentColor" strokeWidth="2"/></svg>,
  sf: () => <svg viewBox="0 0 24 24" fill="currentColor"><polygon points="5,4 15,12 5,20"/><line x1="19" y1="5" x2="19" y2="19" stroke="currentColor" strokeWidth="2"/></svg>,
  dl: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>,
  folder: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>,
  fo: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/><path d="M9 17l3-3-3-3"/><path d="M13 17l3-3-3-3"/></svg>,
  list: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg>,
  autoplay: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="5 3 19 12 5 21 5 3"/><path d="M12 5l7 7-7 7"/></svg>,
  home: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/></svg>,
  shuffle: () => <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg>,
  spinner: () => <span className="spinner" />,
  heart: (filled) => filled
    ? <svg viewBox="0 0 24 24" fill="#ff2a5f" stroke="#ff2a5f" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>
    : <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"/></svg>,
  vol: (l) => {
    if (l === 0) return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>
    if (l < 0.5) return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>
    return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>
  },
}

const fmt = (s) => { if (!s || isNaN(s)) return '0:00'; const m = Math.floor(s / 60); return `${m}:${Math.floor(s % 60).toString().padStart(2,'0')}` }

const coreKey = (t) => (t || '').toLowerCase().replace(/[^a-z0-9\s]/g, '').replace(/\s+/g, ' ').trim()

const filterQueueDups = (list, activeIdx, playedSet) => {
  const seenIds = new Set()
  const seenCores = new Set()
  const result = []
  let idx = activeIdx
  for (let i = 0; i < list.length; i++) {
    const item = list[i]
    if (seenIds.has(item.id) || playedSet?.has(item.id)) { if (i < activeIdx) idx--; continue }
    seenIds.add(item.id)
    const core = coreKey(item.title)
    if (seenCores.has(core)) { if (i < activeIdx) idx--; continue }
    seenCores.add(core)
    result.push(item)
  }
  return { list: result, idx: Math.max(0, Math.min(idx, result.length - 1)) }
}

const getFavArtists = () => {
  try {
    const stats = JSON.parse(localStorage.getItem('playStats') || '{}')
    return Object.entries(stats).sort((a, b) => b[1] - a[1]).slice(0, 5).map(([a]) => a)
  } catch { return [] }
}

const getPlayedHistory = () => {
  try { return new Set(JSON.parse(localStorage.getItem('playedHistory') || '[]')) } catch { return new Set() }
}

const savePlayedHistory = (set) => {
  try {
    const arr = [...set]
    if (arr.length > 500) arr.splice(0, arr.length - 500)
    localStorage.setItem('playedHistory', JSON.stringify(arr))
  } catch {}
}

const pickVaried = (list) => {
  if (!list || list.length === 0) return null
  if (list.length === 1) return list[0]
  const weights = [0.5, 0.3, 0.2]
  const total = weights.slice(0, list.length).reduce((a, b) => a + b, 0)
  let r = Math.random() * total
  for (let i = 0; i < list.length; i++) {
    r -= weights[i] || 0
    if (r <= 0) return list[i]
  }
  return list[list.length - 1]
}

function SkelCard() {
  return <div className="result-item skeleton"><div className="result-thumb-container"><div className="result-thumb-skel"/></div><div className="result-body"><div className="skel-line"/><div className="skel-line" style={{width:'60%'}}/></div></div>
}
function SkelHomeCard() {
  return <div className="home-card skeleton" style={{height:0,paddingBottom:'calc(56.25% + 50px)'}}/>
}
const FALLBACK_ART = `data:image/svg+xml,${encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" fill="white"><circle cx="50" cy="50" r="50" fill="#1e1e2a"/><g transform="translate(26,22)"><path d="M25 46V12l28-5v32"/><circle cx="16" cy="46" r="9" fill="none" stroke="white" stroke-width="3"/><circle cx="38" cy="40" r="9" fill="none" stroke="white" stroke-width="3"/></g></svg>')}`

const onImgError = (e) => {
  if (e.target.dataset.fallback) return
  e.target.dataset.fallback = 'true'
  e.target.src = FALLBACK_ART
}

const normalizeSong = (s) => ({
  ...s,
  id: s?.id || s?.filePath || 'local_' + Date.now(),
  title: s?.title || s?.filename || 'Unknown Local Track',
  artist: s?.artist || 'Local File',
  thumbnail: s?.thumbnail || '',
  isLocal: !!s?.path,
  filePath: s?.path
})

export default function App() {
  const [q, setQ] = useState('')
  const [res, setRes] = useState([])
  const [load, setLoad] = useState(false)
  const [view, setView] = useState('home')
  const [song, setSong] = useState(null)
  const [play, setPlay] = useState(false)
  const [np, setNp] = useState(false)
  const [ct, setCt] = useState(0)
  const [dur, setDur] = useState(0)
  const [vol, setVol] = useState(() => { try { return parseFloat(localStorage.getItem('volume') || '0.7') } catch { return 0.7 } })
  const [mute, setMute] = useState(false)
  const [volDrag, setVolDrag] = useState(false)
  const [dls, setDls] = useState({})
  const [dlf, setDlf] = useState('')
  const [off, setOff] = useState([])
  const [lo, setLo] = useState(false)
  const [queue, setQueue] = useState([])
  const [qi, setQi] = useState(-1)
  const [auto, setAuto] = useState(() => { try { return JSON.parse(localStorage.getItem('autoplay') ?? 'true') } catch { return true } })
  const [radioActive, setRadioActive] = useState(false)
  const [popular, setPopular] = useState([])
  const [plo, setPlo] = useState(false)
  const [suggested, setSuggested] = useState([])
  const [recent, setRecent] = useState(() => { try { return JSON.parse(localStorage.getItem('recentSearches') || '[]') } catch { return [] } })
  const [playedIds, setPlayedIds] = useState(() => getPlayedHistory())
  const [uniqueMode, setUniqueMode] = useState(() => { try { return JSON.parse(localStorage.getItem('uniqueMode') ?? 'true') } catch { return true } })
  const [autoScroll, setAutoScroll] = useState(() => { try { return JSON.parse(localStorage.getItem('autoScroll') ?? 'true') } catch { return true } })
  const [likedSongs, setLikedSongs] = useState(() => { try { return JSON.parse(localStorage.getItem('likedSongs') || '[]') } catch { return [] } })
  const [toastMsg, setToastMsg] = useState('')
  const [activeQueue, setActiveQueue] = useState([])
  const [currentIndex, setCurrentIndex] = useState(-1)
  const [loadingId, setLoadingId] = useState(null)

  const au = useRef(null)
  const st = useRef(null)
  const pv = useRef(0.7)
  const us = useRef(null)
  const ma = useRef(null)
  const volRef = useRef(null)
  const autoRef = useRef(auto)
  const queueRef = useRef(queue)
  const qiRef = useRef(qi)
  const songRef = useRef(song)
  const playRef = useRef(null)
  const toggleRef = useRef(null)
  const nextSongRef = useRef(null)
  const playNextRef = useRef(null)
  const playPrevRef = useRef(null)
  const playedRef = useRef(playedIds)
  const uniqueRef = useRef(uniqueMode)
  const downloadsRef = useRef([])
  const mixQueueRef = useRef(null)
  const activeItemRef = useRef(null)
  const activeQueueRef = useRef([])
  const currentIdxRef = useRef(-1)
  const intentRef = useRef(null)
  const abortRef = useRef(null)
  const preloadedNextRef = useRef(null)
  const preloadingRef = useRef(false)
  const loadingRef = useRef(null)
  useEffect(() => { loadingRef.current = loadingId }, [loadingId])
  useEffect(() => { autoRef.current = auto }, [auto])
  useEffect(() => { queueRef.current = queue }, [queue])
  useEffect(() => { qiRef.current = qi }, [qi])
  useEffect(() => { songRef.current = song }, [song])
  useEffect(() => { playedRef.current = playedIds }, [playedIds])
  useEffect(() => { uniqueRef.current = uniqueMode }, [uniqueMode])
  useEffect(() => { downloadsRef.current = off }, [off])
  useEffect(() => { activeQueueRef.current = activeQueue }, [activeQueue])
  useEffect(() => { currentIdxRef.current = currentIndex }, [currentIndex])

  useEffect(() => { if (autoScroll && activeItemRef.current && mixQueueRef.current) { activeItemRef.current.scrollIntoView({ behavior: 'smooth', block: 'nearest' }) } }, [qi, autoScroll])

  useEffect(() => { savePlayedHistory(playedIds) }, [playedIds])
  useEffect(() => { try { localStorage.setItem('volume', vol.toString()) } catch {} }, [vol])
  useEffect(() => { try { localStorage.setItem('autoplay', JSON.stringify(auto)) } catch {} }, [auto])
  useEffect(() => { try { localStorage.setItem('uniqueMode', JSON.stringify(uniqueMode)) } catch {} }, [uniqueMode])
  useEffect(() => { try { localStorage.setItem('autoScroll', JSON.stringify(autoScroll)) } catch {} }, [autoScroll])
  useEffect(() => { try { localStorage.setItem('likedSongs', JSON.stringify(likedSongs)) } catch {} }, [likedSongs])
  useEffect(() => { if (toastMsg) { const t = setTimeout(() => setToastMsg(''), 2500); return () => clearTimeout(t) } }, [toastMsg])

  const addRecent = useCallback((query) => {
    setRecent(prev => {
      const next = [query, ...prev.filter(r => r !== query)].slice(0, 10)
      try { localStorage.setItem('recentSearches', JSON.stringify(next)) } catch {}
      return next
    })
  }, [])

  useEffect(() => {
    window.electronAPI.getDownloadFolder().then(setDlf)
    us.current = window.electronAPI.onDownloadProgress((d) => {
      setDls(prev => ({ ...prev, [d.videoId]: d }))
      if (d.status === 'complete' || d.status === 'error') {
        setTimeout(() => setDls(prev => { const n = { ...prev }; delete n[d.videoId]; return n }), 5000)
        if (d.status === 'complete') loadOff()
      }
    })
    ma.current = window.electronAPI.onMediaAction((action) => {
      if (action === 'toggle') toggleRef.current?.()
      else if (action === 'next') nextSongRef.current?.()
      else if (action === 'prev') {
        const cur = songRef.current
        if (cur?.isLocal || cur?.path) { playPrevRef.current?.(); return }
        const q = queueRef.current
        const i = qiRef.current
        if (q.length > 0 && i > 0) playRef.current?.(q[i - 1], q, i - 1)
      }
    })
    const tl = window.electronAPI.onToggleLike(() => {
      const s = songRef.current
      if (s) toggleLike(s)
    })
    const ta1 = window.electronAPI.onThumbarPlayPause(() => { toggleRef.current?.() })
    const ta2 = window.electronAPI.onThumbarNext(() => { nextSongRef.current?.() })
    const ta3 = window.electronAPI.onThumbarPrev(() => {
      const cur = songRef.current
      if (cur?.isLocal || cur?.path) { playPrevRef.current?.(); return }
      const q = queueRef.current
      const i = qiRef.current
      if (q.length > 0 && i > 0) playRef.current?.(q[i - 1], q, i - 1)
    })
    const ta4 = window.electronAPI.onThumbarToggleLibrary(() => {
      const s = songRef.current
      if (s) toggleLike(s)
    })
    return () => { us.current?.(); ma.current?.(); tl(); ta1(); ta2(); ta3(); ta4() }
  }, [])

  useEffect(() => {
    if (view === 'home' && !plo) {
      setPlo(true)
      window.electronAPI.getPopular().then(r => {
        setPopular(r || [])
        setPlo(false)
        if (!song && (r || []).length > 0) {
          window.electronAPI.getSimilar({ id: '', title: r[0].title, artist: r[0].artist }, [], getFavArtists()).then(sim => {
            setSuggested((sim || []).filter(v => v.id).slice(0, 12))
          }).catch(() => {})
        }
      })
    }
  }, [view])
  useEffect(() => { if (view === 'downloads') loadOff() }, [view])

  const loadOff = useCallback(async () => {
    setLo(true)
    try { setOff(await window.electronAPI.getOfflineSongs() || []) } catch {}
    setLo(false)
  }, [])

  const search = useCallback(async (q) => {
    if (!q.trim()) { setRes([]); return }
    setLoad(true)
    addRecent(q)
    try { setRes(await window.electronAPI.searchMusic(q) || []) } catch {}
    setLoad(false)
  }, [addRecent])

  useEffect(() => { clearTimeout(st.current); st.current = setTimeout(() => { if (view === 'search') search(q) }, 400); return () => clearTimeout(st.current) }, [q, view, search])

  const markPlayed = useCallback((songId) => {
    setPlayedIds(prev => {
      if (prev.has(songId)) return prev
      const next = new Set(prev)
      next.add(songId)
      return next
    })
  }, [])

  const queueRadio = useCallback(async (seedSong) => {
    if (seedSong.isLocal) { setRadioActive(false); setQueue([seedSong]); return false }
    try {
      const playedArr = [...playedRef.current, seedSong.id]
      const similar = await window.electronAPI.getSimilar({
        id: seedSong.id, title: seedSong.title, artist: seedSong.artist
      }, playedArr) || []
      if (songRef.current?.id !== seedSong.id) return false
      const filtered = similar.filter(v => !playedRef.current.has(v.id) && v.id !== seedSong.id)
      if (filtered.length > 0) {
        setRadioActive(true)
        setQueue([seedSong, ...filtered])
        return true
      }
      setQueue([seedSong])
      setRadioActive(false)
      return false
    } catch (e) { console.error('queue radio error:', e) }
    return false
  }, [])

  const playSong = useCallback(async (s, qList, qIdx) => {
    const a = au.current
    if (!a) return
    s = normalizeSong(s)
    let controller
    try {
      if (qList) {
        if (uniqueRef.current) {
          const { list, idx } = filterQueueDups(qList, qIdx, playedRef.current)
          setQueue(list)
          const clickedIdx = list.findIndex(x => x.id === s.id)
          setQi(clickedIdx >= 0 ? clickedIdx : idx)
        } else {
          setQueue([...qList]); setQi(qIdx)
        }
        if (!s.path && !s.isLocal) {
          setActiveQueue([])
          setCurrentIndex(-1)
          if (queueRef.current !== qList) {
            setRadioActive(true)
            ;(async () => {
              try {
                const mix = await window.electronAPI.getRadioMix(s.id, s.title, s.artist) || []
                if (songRef.current?.id !== s.id) return
                const filtered = mix.filter(v => v.id !== s.id)
                if (filtered.length > 0) {
                  setRadioActive(true)
                  setQueue([s, ...filtered])
                  setQi(0)
                }
              } catch {}
            })()
          }
        }
      }
      // 1. Register intent — the latest click always wins, older fetches are discarded
      intentRef.current = s.id
      abortRef.current?.abort()
      controller = new AbortController()
      abortRef.current = controller
      const { signal } = controller
      if (preloadedNextRef.current && preloadedNextRef.current.id !== s.id) {
        preloadedNextRef.current = null
      }

      // 2. Update UI (show track as loading) but KEEP the current audio playing — no cut-off gap
      setSong(s); setNp(true); setLoadingId(s.id); setCt(0); setDur(0)
      markPlayed(s.id)
      if (!s.path) fetchSuggestions(s)
      try { const stats = JSON.parse(localStorage.getItem('playStats') || '{}'); stats[s.artist] = (stats[s.artist] || 0) + 1; localStorage.setItem('playStats', JSON.stringify(stats)) } catch {}

      // 3. Resolve the next stream URL WITHOUT pausing/clearing the current audio element
      let url
      if (s.path) {
        url = window.electronAPI.getLocalAudioUrl(s.path)
      } else if (preloadedNextRef.current?.id === s.id) {
        url = preloadedNextRef.current.url
        preloadedNextRef.current = null
      } else {
        url = await window.electronAPI.getAudioUrl(s.id)
      }

      // 4. Critical: discard a stale stream if the user clicked a different track meanwhile
      if (signal.aborted || intentRef.current !== s.id) {
        console.log(`[MusikDexo]: Discarding stream for ${s.id}, intent is now ${intentRef.current}`)
        return
      }

      if (!url && !s.path) {
        setToastMsg('Could not load audio. Try again.')
        return
      }

      // 5. New stream is fully ready — only now swap the audio element
      a.pause()
      a.removeAttribute('src')
      a.src = url
      a.load()

      await new Promise((resolve) => {
        if (signal.aborted) return resolve()
        let timer
        const done = () => { cleanup(); resolve() }
        const err = () => { cleanup(); resolve() }
        const onAbort = () => { cleanup(); resolve() }
        const cleanup = () => {
          a.removeEventListener('loadeddata', done)
          a.removeEventListener('error', err)
          signal.removeEventListener('abort', onAbort)
          clearTimeout(timer)
        }
        timer = setTimeout(resolve, 15000)
        a.addEventListener('loadeddata', done, { once: true })
        a.addEventListener('error', err, { once: true })
        signal.addEventListener('abort', onAbort)
      })

      // 6. Intent may have changed while buffering — never let an outdated request steal playback
      if (signal.aborted || intentRef.current !== s.id) return

      try {
        await a.play()
        if (intentRef.current === s.id) setPlay(true)
      } catch (e) { if (e.name !== 'AbortError') console.error('play error:', e) }
    } catch (e) { console.error('play error:', e) }
    finally { if (abortRef.current === controller && intentRef.current === s.id) setLoadingId(null) }
  }, [markPlayed])
  playRef.current = playSong

  // Mirrors the ended/next-track selection logic so the preload targets the actual next track
  const computeNextIndex = () => {
    const q = queueRef.current
    const i = qiRef.current
    if (!q.length || i < 0) return -1
    const cur = songRef.current
    const curCore = coreKey(cur?.title || '')
    const played = playedRef.current
    const startIdx = uniqueRef.current ? 0 : i + 1
    for (let j = startIdx; j < q.length; j++) {
      if (j === i) continue
      if (!played.has(q[j].id) && coreKey(q[j].title) !== curCore) return j
    }
    if (uniqueRef.current) {
      for (let j = 0; j < i; j++) {
        if (!played.has(q[j].id) && coreKey(q[j].title) !== curCore) return j
      }
    }
    return -1
  }

  // Bonus: pre-fetch the next track's stream URL (~90% progress) so Next/ended swaps instantly
  const ensureNextPreload = useCallback(async () => {
    const cur = songRef.current
    if (!cur || cur.isLocal || cur.path) return
    if (preloadingRef.current) return
    if (intentRef.current !== cur.id) return

    let next = null
    const aq = activeQueueRef.current
    const ci = currentIdxRef.current
    if (aq.length > 0 && ci >= 0) {
      next = aq[(ci + 1) % aq.length]
    } else {
      const j = computeNextIndex()
      if (j >= 0) next = queueRef.current[j]
    }
    if (!next || next.id === cur.id) return
    if (preloadedNextRef.current?.id === next.id) return

    preloadingRef.current = true
    try {
      const url = await window.electronAPI.getAudioUrl(next.id)
      if (url && intentRef.current === cur.id) {
        preloadedNextRef.current = { id: next.id, url }
      }
    } catch {}
    preloadingRef.current = false
  }, [])

  const playNext = useCallback(() => {
    let q = activeQueueRef.current
    let i = currentIdxRef.current
    if (!q.length || i < 0) {
      q = queueRef.current
      i = qiRef.current
      if (!q.length || i < 0) return
      const nextIdx = (i + 1) % q.length
      setQi(nextIdx)
      playSong(q[nextIdx], q, nextIdx)
      return
    }
    const nextIdx = (i + 1) % q.length
    setCurrentIndex(nextIdx)
    playSong(q[nextIdx], q, nextIdx)
  }, [])
  playNextRef.current = playNext

  const playPrev = useCallback(() => {
    let q = activeQueueRef.current
    let i = currentIdxRef.current
    if (!q.length || i < 0) {
      q = queueRef.current
      i = qiRef.current
      if (!q.length || i < 0) return
      const prevIdx = (i - 1 + q.length) % q.length
      setQi(prevIdx)
      playSong(q[prevIdx], q, prevIdx)
      return
    }
    const prevIdx = (i - 1 + q.length) % q.length
    setCurrentIndex(prevIdx)
    playSong(q[prevIdx], q, prevIdx)
  }, [])
  playPrevRef.current = playPrev

  const fetchRadio = useCallback(async (seedSong) => {
    if (seedSong.isLocal) {
      const dls = downloadsRef.current
      if (dls.length > 0) {
        const unplayed = dls.filter(v => !playedRef.current.has(v.id))
        const pool = unplayed.length > 0 ? unplayed : dls
        const next = pool[0]
        setRadioActive(false)
        setQueue(dls)
        const idx = dls.indexOf(next)
        setQi(idx >= 0 ? idx : 0)
        playRef.current(next, dls, idx >= 0 ? idx : 0)
        return true
      }
      return false
    }
    try {
      const playedArr = [...playedRef.current]
      const favArtists = getFavArtists()
      const similar = await window.electronAPI.getSimilar({
        id: seedSong.id, title: seedSong.title, artist: seedSong.artist
      }, playedArr, favArtists) || []
      const filtered = similar.filter(v => !playedRef.current.has(v.id))
      const picked = pickVaried(filtered.slice(0, 3))
      if (picked && filtered.length > 0) {
        const rest = filtered.filter(v => v.id !== picked.id)
        setRadioActive(true)
        setQueue([picked, ...rest])
        setQi(0)
        playRef.current(picked, null, 0)
        return true
      }
    } catch (e) { console.error('radio fetch error:', e) }
    const dls = downloadsRef.current
    if (dls.length > 0) {
      const unplayed = dls.filter(v => !playedRef.current.has(v.id))
      const pool = unplayed.length > 0 ? unplayed : dls
      const next = pool[0]
      setRadioActive(false)
      setQueue(dls)
      const idx = dls.indexOf(next)
      setQi(idx >= 0 ? idx : 0)
      playRef.current(next, dls, idx >= 0 ? idx : 0)
      return true
    }
    return false
  }, [])

  const fetchSuggestions = useCallback(async (seedSong) => {
    try {
      const similar = await window.electronAPI.getSimilar({
        id: seedSong.id, title: seedSong.title, artist: seedSong.artist
      }, [...playedRef.current, seedSong.id], getFavArtists()) || []
      const filtered = similar.filter(v => !playedRef.current.has(v.id) && v.id !== seedSong.id)
      setSuggested(filtered.slice(0, 10))
    } catch {}
  }, [])

  useEffect(() => {
    const a = au.current
    if (!a) return
    const tu = () => {
      if (loadingRef.current) {
        setCt(0)
        return
      }
      setCt(a.currentTime)
      if (a.duration > 0 && (a.currentTime / a.duration) >= 0.9) ensureNextPreload()
    }
    const lm = () => setDur(a.duration)
    const en = () => {
      setPlay(false); setCt(0)
      const cur = songRef.current
      if (cur?.isLocal || cur?.path) {
        if (autoRef.current) playNextRef.current?.()
        return
      }
      const q = queueRef.current
      const i = qiRef.current
      if (autoRef.current && q.length > 0 && i >= 0) {
        const curCore = coreKey(cur?.title || '')
        const played = playedRef.current
        const startIdx = uniqueRef.current ? 0 : i + 1
        for (let j = startIdx; j < q.length; j++) {
          if (j === i) continue
          if (!played.has(q[j].id) && coreKey(q[j].title) !== curCore) {
            setQi(j); playRef.current(q[j], q, j); return
          }
        }
        if (uniqueRef.current) {
          for (let j = 0; j < i; j++) {
            if (!played.has(q[j].id) && coreKey(q[j].title) !== curCore) {
              setQi(j); playRef.current(q[j], q, j); return
            }
          }
        }
      }
      if (autoRef.current && cur) {
        fetchRadio(cur)
      }
    }
    const ae = () => { console.error('audio error:', a.error) }
    a.addEventListener('timeupdate', tu)
    a.addEventListener('loadedmetadata', lm)
    a.addEventListener('ended', en)
    a.addEventListener('error', ae)
    return () => {
      a.removeEventListener('timeupdate', tu)
      a.removeEventListener('loadedmetadata', lm)
      a.removeEventListener('ended', en)
      a.removeEventListener('error', ae)
    }
  }, [fetchRadio, ensureNextPreload])

  useEffect(() => { if (au.current) au.current.volume = mute ? 0 : Math.pow(vol, 2) }, [vol, mute])

  useEffect(() => {
    const liked = song ? likedSongs.some(s => s.id === song.id) : false
    window.electronAPI.updatePlaybackState(!!(play && song), liked)
    if (!song) return
    try {
      if ('mediaSession' in navigator) {
        const artwork = song.thumbnail ? [{ src: song.thumbnail, sizes: '512x512', type: 'image/png' }] : []
        navigator.mediaSession.metadata = new MediaMetadata({
          title: song.title,
          artist: song.artist || 'MusikDexo',
          album: 'MusikDexo',
          artwork
        })
        navigator.mediaSession.setActionHandler('play', () => toggleRef.current?.())
        navigator.mediaSession.setActionHandler('pause', () => toggleRef.current?.())
        navigator.mediaSession.setActionHandler('previoustrack', () => {
          const cur = songRef.current
          if (cur?.isLocal || cur?.path) { playPrevRef.current?.(); return }
          const q = queueRef.current
          const i = qiRef.current
          if (q.length > 0 && i > 0) playRef.current?.(q[i - 1], q, i - 1)
        })
        navigator.mediaSession.setActionHandler('nexttrack', () => nextSongRef.current?.())
      }
    } catch (e) {
      console.warn('mediaSession setup failed:', e)
    }
  }, [song, play, likedSongs])

  const toggle = () => {
    const a = au.current
    if (!a || !song) return
    if (play) { a.pause(); setPlay(false) }
    else { a.play().then(() => setPlay(true)).catch(e => console.error(e)) }
  }
  toggleRef.current = toggle
  const toggleM = () => { if (mute) { setMute(false); setVol(pv.current) } else { pv.current = vol; setMute(true) } }
  const seek = (e) => {
    if (!au.current || !dur) return
    const r = e.currentTarget.getBoundingClientRect()
    au.current.currentTime = ((e.clientX - r.left) / r.width) * dur
  }
  const updateVol = useCallback((e) => {
    const el = volRef.current
    if (!el) return
    const r = el.getBoundingClientRect()
    const v = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width))
    setVol(v); setMute(false)
  }, [])
  const startVolDrag = useCallback((e) => { setVolDrag(true); updateVol(e) }, [updateVol])
  useEffect(() => {
    if (!volDrag) return
    const mv = (e) => { e.preventDefault(); updateVol(e) }
    const up = () => setVolDrag(false)
    window.addEventListener('mousemove', mv)
    window.addEventListener('mouseup', up)
    return () => { window.removeEventListener('mousemove', mv); window.removeEventListener('mouseup', up) }
  }, [volDrag, updateVol])
  const dl = (s) => { window.electronAPI.downloadMp3(s.id).catch(e => console.error('download error:', e)) }
  const pickF = async () => { const f = await window.electronAPI.selectDownloadFolder(); if (f) { setDlf(f); loadOff() } }

  const nextSong = () => {
    const cur = songRef.current
    if (cur?.isLocal || cur?.path) { playNextRef.current?.(); return }
    const q = queueRef.current
    const i = qiRef.current
    if (autoRef.current && q.length > 0 && i >= 0) {
      const curCore = coreKey(cur?.title || '')
      const played = playedRef.current
      const startIdx = uniqueRef.current ? 0 : i + 1
      for (let j = startIdx; j < q.length; j++) {
        if (j === i) continue
        if (!played.has(q[j].id) && coreKey(q[j].title) !== curCore) {
          setQi(j); playRef.current(q[j], q, j); return
        }
      }
      if (uniqueRef.current) {
        for (let j = 0; j < i; j++) {
          if (!played.has(q[j].id) && coreKey(q[j].title) !== curCore) {
            setQi(j); playRef.current(q[j], q, j); return
          }
        }
      }
    }
    if (autoRef.current && cur) {
      fetchRadio(cur)
    }
  }
  nextSongRef.current = nextSong

  const handlePlayFromList = (s, list, idx) => {
    if (s.path || s.isLocal) { setActiveQueue(list); setCurrentIndex(idx) }
    playSong(s, list, idx)
  }

  const clearHistory = () => {
    setPlayedIds(new Set())
    localStorage.setItem('playedHistory', '[]')
  }

  const toggleLike = useCallback((s) => {
    setLikedSongs(prev => {
      const exists = prev.find(x => x.id === s.id)
      if (exists) {
        setToastMsg('Removed from Liked Songs')
        return prev.filter(x => x.id !== s.id)
      }
      setToastMsg('Added to Liked Songs')
      return [{ id: s.id, title: s.title, artist: s.artist, thumbnail: s.thumbnail || '', path: s.path }, ...prev]
    })
  }, [])

  const pct = dur > 0 ? (ct / dur) * 100 : 0
  const active = Object.values(dls).filter(d => d.status !== 'complete' && d.status !== 'error')

  const homeUnplayedCount = popular.filter(s => !playedIds.has(s.id)).length

  return (
    <>
      <div className="titlebar">
        <div className="titlebar-brand">
          <img className="titlebar-logo" src={logoUrl} alt="" />
          <span className="titlebar-title">MusikDexo</span>
        </div>
        <div className="titlebar-controls">
          <button className="win-btn minimize" onClick={() => window.electronAPI.minimize()} title="Minimize"><svg viewBox="0 0 12 12"><rect x="2" y="5.5" width="8" height="1" fill="currentColor"/></svg></button>
          <button className="win-btn maximize" onClick={() => window.electronAPI.maximize()} title="Maximize"><svg viewBox="0 0 12 12"><rect x="2.5" y="2.5" width="7" height="7" rx="0" fill="none" stroke="currentColor" strokeWidth="1"/></svg></button>
          <button className="win-btn close" onClick={() => window.electronAPI.close()} title="Close"><svg viewBox="0 0 12 12"><path d="M3 3l6 6M9 3l-6 6" stroke="currentColor" strokeWidth="1.2" fill="none"/></svg></button>
        </div>
      </div>

      <div className="app-container">
        <div className="main-layout">
          <div className="sidebar">
            <div className={`sidebar-icon ${view === 'home' ? 'active' : ''}`} onClick={() => { setView('home'); setNp(false) }} title="Home">{S.home()}</div>
            <div className={`sidebar-icon ${view === 'search' ? 'active' : ''}`} onClick={() => { setView('search'); setNp(false) }} title="Search">{S.search()}</div>
            <div className={`sidebar-icon ${view === 'downloads' ? 'active' : ''}`} onClick={() => { setView('downloads'); setNp(false) }} title="Downloads">{S.folder()}{active.length > 0 && <span className="sidebar-badge">{active.length}</span>}</div>
            <div className={`sidebar-icon ${view === 'liked' ? 'active' : ''}`} onClick={() => { setView('liked'); setNp(false) }} title="Liked Songs">{S.heart(false)}{likedSongs.length > 0 && <span className="sidebar-badge">{likedSongs.length}</span>}</div>
          </div>

          <div className="content-area">
            {active.length > 0 && (
              <div className="dl-meter-bar">
                {active.map(d => (
                  <div key={d.videoId} className="dl-meter-item">
                    <div className="dl-meter-label">{d.status} — {d.progress}%</div>
                    <div className="dl-meter-track"><div className="dl-meter-fill" style={{ width: `${d.progress}%` }} /></div>
                  </div>
                ))}
              </div>
            )}

            {view === 'home' && !np && (
              <div className="view-fade-in home-view">
                <div className="home-hero">
                  <h1>Discover & Stream</h1>
                  <p>Listen to any music, free and ad-free</p>
                </div>

                {recent.length > 0 && (
                  <div className="home-section">
                    <div className="home-section-title">Recent Searches</div>
                    <div>{recent.map((r, i) => (
                      <span key={i} className="recent-tag" onClick={() => { setView('search'); setQ(r) }}>{r}
                        <button className="recent-tag-del" onClick={e => { e.stopPropagation(); setRecent(prev => { const n = prev.filter((_, j) => j !== i); try { localStorage.setItem('recentSearches', JSON.stringify(n)) } catch {} return n }) }}>✕</button>
                      </span>
                    ))}</div>
                  </div>
                )}

                <div className="home-section">
                  <div className="home-section-header">
                    <div className="home-section-title">Popular Now</div>
                    <div style={{display:'flex',alignItems:'center',gap:'8px'}}>
                      {uniqueMode && homeUnplayedCount < popular.length && (
                        <span className="shuffle-hint">{S.shuffle()} {homeUnplayedCount} new</span>
                      )}
                      <span className="home-section-badge" onClick={clearHistory} style={{cursor:'pointer'}} title="Reset play history">Reset</span>
                    </div>
                  </div>
                  {plo ? (
                    <div className="home-grid">
                      {Array.from({length:6}).map((_,i) => <SkelHomeCard key={i}/>)}
                    </div>
                  ) : popular.length > 0 ? (
                    <div className="home-grid">
                      {popular.map((s, idx) => {
                        const alreadyPlayed = playedIds.has(s.id)
                        return (
                        <div key={s.id} className={`home-card ${alreadyPlayed ? 'played' : ''}${loadingId === s.id ? ' loading' : ''}`} onClick={() => handlePlayFromList(s, popular, idx)}>
                          <div className="home-card-img-wrap">
                            <img className="home-card-img" src={s.thumbnail} alt="" loading="lazy" onError={onImgError} />
                            <div className="home-card-play">
                              <button className="home-card-play-btn">{loadingId === s.id ? S.spinner() : S.play()}</button>
                            </div>
                          </div>
                          <div className="home-card-body">
                            <div className="home-card-title">{s.title}</div>
                            <div className="home-card-artist">{s.artist}</div>
                          </div>
                        </div>
                      )})}
                    </div>
                  ) : null}
                </div>

                {suggested.length > 0 && (
                  <div className="home-section">
                    <div className="home-section-header">
                      <div className="home-section-title">Suggested for You</div>
                      <span className="home-section-badge">{suggested.length} tracks</span>
                    </div>
                    <div className="home-grid">
                      {suggested.map((s, idx) => {
                        const alreadyPlayed = playedIds.has(s.id)
                        return (
                        <div key={s.id} className={`home-card ${alreadyPlayed ? 'played' : ''}${loadingId === s.id ? ' loading' : ''}`} onClick={() => handlePlayFromList(s, suggested, idx)}>
                          <div className="home-card-img-wrap">
                            <img className="home-card-img" src={s.thumbnail} alt="" loading="lazy" onError={onImgError} />
                            <div className="home-card-play">
                              <button className="home-card-play-btn">{loadingId === s.id ? S.spinner() : S.play()}</button>
                            </div>
                          </div>
                          <div className="home-card-body">
                            <div className="home-card-title">{s.title}</div>
                            <div className="home-card-artist">{s.artist}</div>
                          </div>
                        </div>
                      )})}
                    </div>
              </div>
            )}
              </div>
            )}

            {view === 'liked' && !np && (
              <div className="view-fade-in liked-view">
                <div className="liked-header">
                  <h2>Liked Songs</h2>
                  <span className="liked-count">{likedSongs.length} {likedSongs.length === 1 ? 'song' : 'songs'}</span>
                  {likedSongs.length > 0 && <button className="liked-clear-btn" onClick={() => { setLikedSongs([]); setToastMsg('All liked songs cleared') }}>Clear All</button>}
                </div>
                {likedSongs.length > 0 ? (
                  <div className="liked-grid">
                    {likedSongs.map((s, idx) => {
                      const alreadyPlayed = playedIds.has(s.id)
                      return (
                      <div key={s.id} className={`result-item ${song?.id === s.id ? 'playing' : ''} ${alreadyPlayed ? 'played' : ''}${loadingId === s.id ? ' loading' : ''}`}
                        onClick={() => handlePlayFromList(s, likedSongs, idx)}>
                        <div className="result-thumb-container">
                          <img className="result-thumb" src={s.path ? window.electronAPI.getLocalCoverUrl(s.path) : s.thumbnail} alt="" loading="lazy" onError={onImgError} />
                          <div className="result-play-overlay">
                            <button className="result-play-btn" onClick={e => { e.stopPropagation(); handlePlayFromList(s, likedSongs, idx) }}>{loadingId === s.id ? S.spinner() : S.play()}</button>
                          </div>
                        </div>
                        <div className="result-body">
                          <div className="result-title">{s.title}</div>
                          <div className="result-artist">{s.artist}</div>
                        </div>
                        <button className="result-like-btn" onClick={e => { e.stopPropagation(); toggleLike(s) }} title="Unlike">{S.heart(true)}</button>
                      </div>
                    )})}
                  </div>
                ) : <div className="empty-state">{S.heart(false)}<h3>No liked songs</h3><p>Tap the heart icon on any song to save it here</p></div>}
              </div>
            )}

            {view === 'search' && !np && (
              <div className="view-fade-in">
                <div className="search-container">
                  <div className="search-bar">
                    <input placeholder="Search for music..." value={q} onChange={e => setQ(e.target.value)} autoFocus />
                    <span className="search-icon">{S.search()}</span>
                  </div>
                </div>
                <div className="results-area">
                  {load ? (
                    <div className="results-grid">
                      {Array.from({length:8}).map((_,i) => <SkelCard key={i}/>)}
                    </div>
                  ) : res.length > 0 ? (
                    <div className="results-grid">
                      {res.map((s, idx) => {
                        const alreadyPlayed = playedIds.has(s.id)
                        return (
                        <div key={s.id}
                          className={`result-item ${song?.id === s.id && !song?.path ? 'playing' : ''} ${alreadyPlayed ? 'played' : ''}${loadingId === s.id ? ' loading' : ''}`}
                          onClick={() => handlePlayFromList(s, res, idx)}>
                          <div className="result-thumb-container">
                            <img className="result-thumb" src={s.thumbnail} alt="" loading="lazy" onError={onImgError} />
                            <span className="result-duration-badge">{s.durationStr}</span>
                            <div className="result-play-overlay">
                              <button className="result-play-btn" onClick={e => { e.stopPropagation(); handlePlayFromList(s, res, idx) }}>{loadingId === s.id ? S.spinner() : S.play()}</button>
                            </div>
                          </div>
                          <div className="result-body">
                            <div className="result-title">{s.title}</div>
                            <div className="result-artist">{s.artist}</div>
                          </div>
                          <button className="result-dl-btn" onClick={e => { e.stopPropagation(); dl(s) }} title="Download MP3">{S.dl()}</button>
                        </div>
                      )})}
                    </div>
                  ) : q.trim() ? <div className="empty-state">{S.music()}<h3>No results</h3><p>Try a different search</p></div>
                    : <div className="empty-state">{S.music()}<h3>Search for music</h3><p>Find songs from YouTube</p></div>}
                </div>
              </div>
            )}

            {np && song && (
              <div className="view-fade-in now-playing-view">
                <button className="now-playing-back" onClick={() => setNp(false)} title="Back">{view === 'search' ? S.list() : S.search()}</button>
                <div className="now-playing-content">
                  <div className="np-artwork-wrap">
                    <img className="np-artwork"
                      src={song.path ? window.electronAPI.getLocalCoverUrl(song.path) : song.thumbnail}
                      alt="" onError={onImgError} />
                  </div>
                  <h2 className="np-title">{song.title}</h2>
                  <p className="np-artist">{song.artist}</p>
                  <div className="np-progress">
                    <span className="tm">{fmt(ct)}</span>
                    <div className="progress-bar np-bar" onClick={seek}>
                      <div className="progress-bar-fill" style={{ width: `${pct}%` }} />
                    </div>
                    <span className="tm">{fmt(dur)}</span>
                  </div>
                  <div className="np-controls">
                    <button className="bar-btn" onClick={() => { if (song?.isLocal || song?.path) { playPrevRef.current?.() } else if (queue.length > 0 && qi > 0) playSong(queue[qi - 1], queue, qi - 1) }} title="Previous">{S.sb()}</button>
                    <button className="bar-btn play-big" onClick={toggle}>{loadingId === song?.id ? S.spinner() : (play ? S.pause() : S.play())}</button>
                    <button className="bar-btn" onClick={nextSong} title="Next">{S.sf()}</button>
                  </div>
                  <div className="np-queue-info">
                    {radioActive && <span className="np-radio-badge">Radio</span>}
                    <span>Up next: {song.isLocal && activeQueue.length > 0 && currentIndex >= 0 ? (currentIndex < activeQueue.length - 1 ? activeQueue[currentIndex + 1].title : activeQueue[0].title) : qi < queue.length - 1 ? queue[qi + 1].title : (radioActive ? 'Finding similar songs...' : 'none')}</span>
                    <div className="np-autoplay-toggle">
                      <span className={`np-autoplay-btn ${auto ? 'on' : ''}`} onClick={() => setAuto(!auto)}>
                        {S.autoplay()} Autoplay
                      </span>
                      <span className={`np-autoplay-btn ${uniqueMode ? 'on' : ''}`} onClick={() => setUniqueMode(!uniqueMode)}>
                        {S.shuffle()} Unique
                      </span>
                    </div>
                  </div>
                  {queue.length > 1 && (
                    <div className="np-queue-drawer">
                      {queue.map((qItem, qIdx) => (
                        <div key={qItem.id + qIdx} className={`np-queue-item ${qIdx === qi ? 'active' : ''}`} onClick={() => playSong(qItem, queue, qIdx)}>
                          <span className="np-queue-item-idx">{qIdx + 1}</span>
                          <span className="np-queue-item-title">{qItem.title}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            )}

            {view === 'downloads' && !np && (
              <div className="view-fade-in downloads-view">
                <div className="dls-header">
                  <h2>Downloads</h2>
                  <div className="dls-folder">
                    <span className="dls-folder-path" title={dlf}>{dlf || 'No folder selected'}</span>
                    <button className="folder-btn" onClick={pickF}>{S.fo()}</button>
                  </div>
                </div>

                {active.length > 0 && (
                  <div className="active-dls">
                    <h3>Active Downloads</h3>
                    {active.map(d => (
                      <div key={d.videoId} className="dl-item">
                        <div className="dl-info">
                          <span className="dl-status">{d.status}</span>
                          <span className="dl-pct">{d.progress}%</span>
                        </div>
                        <div className="dl-bar"><div className="dl-fill" style={{ width: `${d.progress}%` }} /></div>
                      </div>
                    ))}
                  </div>
                )}

                <div className="offline-section">
                  <h3>Offline Library</h3>
                  {lo ? (
                    <div>
                      {Array.from({length:5}).map((_,i) => <SkelCard key={i}/>)}
                    </div>
                  ) : off.length > 0 ? (
                    <div className="offline-list">
                      {off.map((s, idx) => (
                          <div key={s.id} className={`song-card ${song?.id === s.id && song?.path === s.path ? 'playing' : ''}`}
                          onClick={() => { setActiveQueue(off); setCurrentIndex(idx); playSong(s, off, idx) }}>
                          <img className="song-card-thumb"
                            src={s.hasCover ? window.electronAPI.getLocalCoverUrl(s.path) : ''}
                            alt="" onError={onImgError} />
                          <div className="song-card-info">
                            <div className="song-card-title">{s.title}</div>
                            <div className="song-card-artist">{s.artist}</div>
                          </div>
                          <div className="song-card-actions" onClick={e => e.stopPropagation()}>
                            <button className="song-card-btn play" onClick={() => { setActiveQueue(off); setCurrentIndex(idx); playSong(s, off, idx) }} title="Play">{loadingId === s.id ? S.spinner() : S.play()}</button>
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : <div className="empty-state" style={{ padding: '40px 0' }}>{S.music()}<h3>No offline songs</h3><p>Download music from Search</p></div>}
                </div>
              </div>
            )}
          </div>

          {song && (
            <div className="right-panel">
              <div className="rp-section">
                <div className="rp-title">Now Playing</div>
                <div className="rp-item" style={{cursor:'default'}}>
                  <img className="rp-thumb"
                    src={song.path ? window.electronAPI.getLocalCoverUrl(song.path) : song.thumbnail}
                    alt="" onError={onImgError} />
                  <div className="rp-info">
                    <div className="rp-item-title">{song.title}</div>
                    <div className="rp-item-artist">{song.artist}</div>
                  </div>
                </div>
                <div className="np-autoplay-toggle" style={{padding:'6px 8px'}}>
                  <span className={`np-autoplay-btn ${auto ? 'on' : ''}`} onClick={() => setAuto(!auto)}>
                    {S.autoplay()} Autoplay
                  </span>
                  <span className={`np-autoplay-btn ${uniqueMode ? 'on' : ''}`} onClick={() => setUniqueMode(!uniqueMode)}>
                    {S.shuffle()} Unique
                  </span>
                </div>
              </div>
              <div className="rp-section rp-mix">
                <div className="rp-title">Mix Queue</div>
                {queue.length > 0 ? (
                  <div className="mix-queue-list">
                    {queue.map((qItem, qIdx) => (
                      <div key={qItem.id + qIdx}
                        className={`rp-item ${qIdx === qi ? 'active' : ''}`}
                        onClick={() => playSong(qItem, queue, qIdx)}>
                        {qIdx === qi ? <span className="rp-playing">♪</span> : <span style={{width:14,flexShrink:0}}/>}
                        <img className="rp-thumb"
                          src={qItem.path ? window.electronAPI.getLocalCoverUrl(qItem.path) : qItem.thumbnail}
                          alt="" onError={onImgError} />
                        <div className="rp-info">
                          <div className="rp-item-title">{qItem.title}</div>
                          <div className="rp-item-artist">{qItem.artist}</div>
                          {qItem.path && <div className="rp-item-dur">{qItem.duration ? fmt(qItem.duration) : qItem.durationStr || ''}</div>}
                        </div>
                      </div>
                    ))}
                  </div>
                ) : <div className="rp-empty">No upcoming songs</div>}
              </div>
            </div>
          )}

        </div>

        <div className="player-bar">
          {song ? (
            <>
              <div className="bar-left">
                <img className="bar-thumb"
                  src={song.path ? window.electronAPI.getLocalCoverUrl(song.path) : song.thumbnail}
                  alt="" onError={onImgError}
                  onClick={() => setNp(true)} />
                <div className="bar-info" onClick={() => setNp(true)}>
                  <div className="bar-title">{song.title}</div>
                  <div className="bar-artist">{song.artist}</div>
                  <div className="bar-queue-info">{radioActive ? 'Radio' : queue.length > 1 ? `${qi + 1}/${queue.length}` : ''}</div>
                </div>
              </div>
              <div className="bar-center">
                <div className="bar-controls">
                  <button className="bar-btn" onClick={() => { if (song?.isLocal || song?.path) { playPrevRef.current?.() } else if (queue.length > 0 && qi > 0) playSong(queue[qi - 1], queue, qi - 1) }} title="Previous">{S.sb()}</button>
                  <button className="bar-btn play-btn" onClick={toggle}>{loadingId === song?.id ? S.spinner() : (play ? S.pause() : S.play())}</button>
                  <button className="bar-btn" onClick={nextSong} title="Next">{S.sf()}</button>
                </div>
                <div className="bar-progress-group">
                  <span className="tm">{fmt(ct)}</span>
                  <div className="progress-bar" onClick={seek}>
                    <div className="progress-bar-fill" style={{ width: `${pct}%` }} />
                  </div>
                  <span className="tm">{fmt(dur)}</span>
                </div>
              </div>
              <div className="bar-right">
                <button className={`bar-like-btn ${song ? likedSongs.some(s => s.id === song.id) ? 'liked' : '' : ''}`}
                  onClick={() => { if (song) toggleLike(song) }} title={song && likedSongs.some(s => s.id === song.id) ? 'Liked' : 'Like'}>
                  {S.heart(song ? likedSongs.some(s => s.id === song.id) : false)}
                </button>
                <div className="bar-volume">
                  <span className="vol-icon" onClick={toggleM}>{S.vol(mute ? 0 : vol)}</span>
                  <div className={`vol-slider ${volDrag ? 'dragging' : ''}`} ref={volRef} onMouseDown={startVolDrag}>
                    <div className="vol-fill" style={{ width: `${(mute ? 0 : vol) * 100}%` }} />
                    <div className="vol-thumb" style={{ left: `${(mute ? 0 : vol) * 100}%` }} />
                  </div>
                </div>
                <button className={`bar-btn ${uniqueMode ? 'on' : ''}`} onClick={() => setUniqueMode(!uniqueMode)} title={uniqueMode ? 'Unique mode on' : 'Unique mode off'}>{S.shuffle()}</button>
                <button className={`bar-btn auto-btn ${auto ? 'on' : ''}`} onClick={() => setAuto(!auto)} title={auto ? 'Autoplay on' : 'Autoplay off'}>{S.autoplay()}</button>
                {!song.path && <button className="bar-dl-btn" onClick={() => dl(song)} title="Download MP3">{S.dl()}</button>}
                <button className="bar-btn" onClick={() => setView('downloads')} title="Downloads">{S.folder()}</button>
              </div>
            </>
          ) : <div className="bar-empty">Search and play a song to get started</div>}
        </div>
      </div>

      <audio ref={au} preload="auto" />
      {toastMsg && <div className="toast-notification">{toastMsg}</div>}
    </>
  )
}
