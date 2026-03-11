import { useState, useEffect } from "react";
import { Routes, Route, NavLink, useNavigate, useLocation } from "react-router-dom";
import Dashboard from "./pages/Dashboard";
import NewScrape from "./pages/NewScrape";
import ArticlesBrowser from "./pages/ArticlesBrowser";
import BrandTracker from "./pages/BrandTracker";
import Jobs from "./pages/Jobs";
import Diagnostics from "./pages/Diagnostics";
import "./index.css";

const NAV = [
  { id: "dashboard", label: "Dashboard", icon: "◈", path: "/" },
  { id: "scrape", label: "New Scrape", icon: "⊕", path: "/scrape" },
  { id: "articles", label: "Articles", icon: "≡", path: "/articles" },
  { id: "brands", label: "Brand Tracker", icon: "🏢", path: "/brands" },
  { id: "jobs", label: "Jobs", icon: "◎", path: "/jobs" },
  { id: "diagnostics", label: "Diagnostics", icon: "⎋", path: "/diagnostics" },
];

export default function App() {
  const [apiStatus, setApiStatus] = useState("checking"); // "online" | "offline" | "checking"

  useEffect(() => {
    let ws;
    let pollInterval;

    const checkHealth = async () => {
      try {
        const resp = await fetch("/api/diagnostics/health");
        if (resp.ok) {
          setApiStatus("online");
        } else {
          setApiStatus("offline");
        }
      } catch (err) {
        setApiStatus("offline");
      }
    };

    let reconnectAttempts = 0;
    const connect = () => {
      if (ws) {
        ws.onclose = null;
        ws.close();
      }

      const loc = window.location;
      const protocol = loc.protocol === "https:" ? "wss:" : "ws:";
      const host = loc.host;
      // Use loc.host directly to leverage Vite proxy
      ws = new WebSocket(`${protocol}//${host}/api/articles/ws/stats`);

      ws.onopen = () => {
        reconnectAttempts = 0;
        setApiStatus("online");
      };

      ws.onmessage = (event) => {
        setApiStatus("online");
        // Could also update a global stats state here if needed
      };

      ws.onerror = (err) => {
        console.error("WebSocket Error:", err);
        setApiStatus("offline");
        checkHealth();
      };

      ws.onclose = (e) => {
        const delay = Math.min(1000 * Math.pow(2, reconnectAttempts), 30000);
        reconnectAttempts++;
        console.log(`WebSocket closed. Reconnecting in ${delay}ms...`, e.reason);
        setTimeout(connect, delay);
      };
    };

    connect();
    pollInterval = setInterval(checkHealth, 30000);
    checkHealth();

    return () => {
      if (ws) ws.close();
      if (pollInterval) clearInterval(pollInterval);
    };
  }, []);

  const statusColor = apiStatus === "online" ? "var(--success)" : apiStatus === "offline" ? "var(--danger)" : "var(--warning)";
  const statusLabel = apiStatus === "online" ? "API Connected" : apiStatus === "offline" ? "API Offline" : "Connecting...";

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="sidebar-brand">
          <div className="brand-icon">⬡</div>
          <div>
            <div className="brand-name">NEXUS</div>
            <div className="brand-sub">Global Intelligence</div>
          </div>
        </div>
        <nav className="sidebar-nav">
          {NAV.map((n) => (
            <NavLink
              key={n.id}
              to={n.path}
              className={({ isActive }) => `nav-item ${isActive ? "active" : ""}`}
            >
              <span className="nav-icon">{n.icon}</span>
              <span>{n.label}</span>
            </NavLink>
          ))}
        </nav>
        <div className="sidebar-footer">
          <div className="status-dot" style={{ background: statusColor, boxShadow: `0 0 6px ${statusColor}` }} />
          <span>{statusLabel}</span>
        </div>
      </aside>

      <main className="main-content">
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/scrape" element={<NewScrape />} />
          <Route path="/articles" element={<ArticlesBrowser />} />
          <Route path="/brands" element={<BrandTracker />} />
          <Route path="/jobs" element={<Jobs />} />
          <Route path="/diagnostics" element={<Diagnostics />} />
        </Routes>
      </main>
    </div>
  );
}
