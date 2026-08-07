import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './styles.css'

class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props)
    this.state = { hasError: false }
  }
  static getDerivedStateFromError() {
    return { hasError: true }
  }
  render() {
    if (this.state.hasError) {
      return (
        <div style={{ height: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center', background: '#0a0a0f', color: '#e8e8f0', fontFamily: 'Segoe UI, sans-serif', textAlign: 'center', padding: '24px', boxSizing: 'border-box' }}>
          <div>
            <h2 style={{ margin: '0 0 8px' }}>Something went wrong</h2>
            <p style={{ margin: '0 0 16px', color: '#9a9ab0' }}>The player hit an unexpected error.</p>
            <button
              style={{ background: '#7c5cff', border: 'none', color: '#fff', padding: '8px 20px', borderRadius: '8px', cursor: 'pointer', fontSize: '14px' }}
              onClick={() => { window.location.reload() }}>
              Reload Player
            </button>
          </div>
        </div>
      )
    }
    return this.props.children
  }
}

ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </React.StrictMode>
)
