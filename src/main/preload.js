const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('electronAPI', {
  minimize: () => ipcRenderer.invoke('window-minimize'),
  maximize: () => ipcRenderer.invoke('window-maximize'),
  close: () => ipcRenderer.invoke('window-close'),
  searchMusic: (q) => ipcRenderer.invoke('search-music', q),
  getPopular: () => ipcRenderer.invoke('get-popular'),
  downloadMp3: (id) => ipcRenderer.invoke('download-mp3', id),
  cancelDownload: (id) => ipcRenderer.invoke('cancel-download', id),
  getDownloadFolder: () => ipcRenderer.invoke('get-download-folder'),
  selectDownloadFolder: () => ipcRenderer.invoke('select-download-folder'),
  getOfflineSongs: () => ipcRenderer.invoke('get-offline-songs'),
  getYtAudioUrl: (id) => `yt-audio://${id}`,
  getAudioUrl: (id) => ipcRenderer.invoke('get-audio-url', id),
  getLocalAudioUrl: (fp) => 'local-audio://' + encodeURIComponent(fp),
  getLocalCoverUrl: (fp) => 'local-cover://' + encodeURIComponent(fp),
  getSimilar: (song, playedIds, favArtists) => ipcRenderer.invoke('get-similar', song, playedIds || [], favArtists || []),
  getRadioMix: (videoId, title, artist) => ipcRenderer.invoke('get-radio-mix', videoId, title, artist),
  onMediaAction: (cb) => {
    const h = (_e, action) => cb(action)
    ipcRenderer.on('media-action', h)
    return () => ipcRenderer.removeListener('media-action', h)
  },
  updatePlaybackState: (isPlaying, isAdded) => ipcRenderer.send('update-playback-state', { isPlaying, isAdded }),
  onDownloadProgress: (cb) => {
    const h = (_e, d) => cb(d)
    ipcRenderer.on('download-progress', h)
    return () => ipcRenderer.removeListener('download-progress', h)
  },
  onToggleLike: (cb) => {
    const h = () => cb()
    ipcRenderer.on('toggle-like-current', h)
    return () => ipcRenderer.removeListener('toggle-like-current', h)
  },
  onThumbarToggleLibrary: (cb) => {
    const h = () => cb()
    ipcRenderer.on('thumbar-toggle-library', h)
    return () => ipcRenderer.removeListener('thumbar-toggle-library', h)
  },
  onThumbarPrev: (cb) => {
    const h = () => cb()
    ipcRenderer.on('thumbar-prev', h)
    return () => ipcRenderer.removeListener('thumbar-prev', h)
  },
  onThumbarPlayPause: (cb) => {
    const h = () => cb()
    ipcRenderer.on('thumbar-play-pause', h)
    return () => ipcRenderer.removeListener('thumbar-play-pause', h)
  },
  onThumbarNext: (cb) => {
    const h = () => cb()
    ipcRenderer.on('thumbar-next', h)
    return () => ipcRenderer.removeListener('thumbar-next', h)
  },
})
