import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { QueryProvider } from './lib/query.tsx'
import { initAnalytics } from './lib/analytics'
import { IconContext } from './components/icons'

// Initialize Amplitude
initAnalytics()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <QueryProvider>
      {/* Single global icon weight for visual consistency across the app. */}
      <IconContext.Provider value={{ weight: 'regular' }}>
        <App />
      </IconContext.Provider>
    </QueryProvider>
  </StrictMode>,
)
