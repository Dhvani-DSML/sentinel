import { useState, useRef, useEffect } from "react";
import {
  LayoutDashboard, FolderKanban, CheckSquare, Users, Settings,
  Search, Bell, Plus, ArrowUpRight, MoreHorizontal, ChevronDown,
  CircleHelp, Zap, Clock3, Menu, X
} from "lucide-react";

const projects = [
  { name: "Website Redesign", team: "Design team", progress: 78, color: "violet", due: "Dec 12, 2026", status: "On track" },
  { name: "Mobile Application", team: "Product team", progress: 54, color: "blue", due: "Dec 18, 2026", status: "In progress" },
  { name: "Customer Portal", team: "Engineering", progress: 32, color: "orange", due: "Dec 22, 2026", status: "At risk" },
];
const initialTasks = [
  { title: "Finalize homepage wireframes", project: "Website Redesign", assignee: "AM", due: "Today", status: "In review", color: "purple" },
  { title: "Implement authentication flow", project: "Mobile Application", assignee: "RK", due: "Dec 02", status: "In progress", color: "blue" },
  { title: "Review API documentation", project: "Customer Portal", assignee: "JD", due: "Dec 04", status: "To do", color: "gray" },
  { title: "Prepare launch checklist", project: "Website Redesign", assignee: "SK", due: "Dec 06", status: "Completed", color: "green" },
];

function useCountUp(endValue, duration = 1000) {
  const [count, setCount] = useState(0);

  useEffect(() => {
    // Parse numeric value and potential decimal / suffix
    const numericMatch = String(endValue).match(/^([\d.]+)(.*)$/);
    if (!numericMatch) return;
    const target = parseFloat(numericMatch[1]);
    const suffix = numericMatch[2] || "";
    const isDecimal = String(endValue).includes(".");
    const decimals = isDecimal ? (String(endValue).split(".")[1] || "").length : 0;

    let startTime = null;
    let animationFrameId = null;

    const animate = (timestamp) => {
      if (!startTime) startTime = timestamp;
      const elapsed = timestamp - startTime;
      const progress = Math.min(elapsed / duration, 1);
      // easeOutExpo or easeOutQuad
      const easeProgress = 1 - Math.pow(1 - progress, 3);
      const current = target * easeProgress;

      if (progress < 1) {
        setCount(decimals > 0 ? current.toFixed(decimals) + suffix : Math.round(current) + suffix);
        animationFrameId = requestAnimationFrame(animate);
      } else {
        setCount(endValue);
      }
    };

    animationFrameId = requestAnimationFrame(animate);
    return () => cancelAnimationFrame(animationFrameId);
  }, [endValue, duration]);

  return count;
}

function App() {
  const [active, setActive] = useState("Overview");
  const [mobileOpen, setMobileOpen] = useState(false);
  const [showNotice, setShowNotice] = useState(false);
  const [tasks, setTasks] = useState(initialTasks.map((t, i) => ({ ...t, id: i, done: t.status === "Completed" })));
  const [loaded, setLoaded] = useState(false);
  const noticeRef = useRef(null);

  useEffect(() => {
    const timer = setTimeout(() => setLoaded(true), 50);
    return () => clearTimeout(timer);
  }, []);

  useEffect(() => {
    function handleClickOutside(event) {
      if (noticeRef.current && !noticeRef.current.contains(event.target)) {
        setShowNotice(false);
      }
    }
    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, []);

  const nav = [
    { label: "Overview", icon: LayoutDashboard },
    { label: "Projects", icon: FolderKanban },
    { label: "My Tasks", icon: CheckSquare },
    { label: "Team", icon: Users },
  ];

  const toggleTask = (id) => {
    setTasks(tasks.map(t => t.id === id ? { ...t, done: !t.done } : t));
  };

  return (
    <div className="app-shell">
      <aside className={`sidebar ${mobileOpen ? "open" : ""}`}>
        <div className="brand"><div className="brand-mark"><Zap size={19} fill="currentColor" /></div><span>NEXUS</span><button className="mobile-close" onClick={() => setMobileOpen(false)}><X size={18}/></button></div>
        <div className="workspace-switch"><div className="workspace-avatar">S</div><div><strong>Studio Workspace</strong><small>Free plan</small></div><ChevronDown size={15}/></div>
        <div className="nav-label">WORKSPACE</div>
        <nav>{nav.map(({label, icon: Icon}) => <button key={label} className={`nav-item ${active === label ? "active" : ""}`} onClick={() => {setActive(label); setMobileOpen(false);}}><Icon size={17}/>{label}{label === "My Tasks" && <span className="nav-count">8</span>}</button>)}</nav>
        <div className="nav-label projects-label">YOUR PROJECTS <button aria-label="Add project"><Plus size={15}/></button></div>
        <div className="project-link"><i className="dot violet-dot"/> Website Redesign</div>
        <div className="project-link"><i className="dot blue-dot"/> Mobile Application</div>
        <div className="project-link"><i className="dot orange-dot"/> Customer Portal</div>
        <div className="sidebar-bottom"><button className="nav-item"><CircleHelp size={17}/>Help & support</button><button className="nav-item"><Settings size={17}/>Settings</button><div className="profile"><div className="profile-avatar">DR</div><div><strong>Dhvani Rana</strong><small>Workspace admin</small></div><MoreHorizontal size={18}/></div></div>
      </aside>
      {mobileOpen && <button className="scrim" onClick={() => setMobileOpen(false)} aria-label="Close menu"/>}
      <main className="main-area">
        <header className="topbar"><button className="mobile-menu" onClick={() => setMobileOpen(true)}><Menu/></button><div className="breadcrumb">Workspace <span>/</span> <strong>{active}</strong></div>
          <div className="top-actions">
            <button className="icon-button search-button"><Search size={18}/></button>
            <div style={{ position: 'relative' }} ref={noticeRef}>
              <button className="icon-button notification-button" onClick={() => setShowNotice(!showNotice)}><Bell size={18}/><i/></button>
              {showNotice && (
                <div className="notice-dropdown">
                  <div className="notice-header">Notifications</div>
                  <div className="notice-item">New project assigned: Mobile App</div>
                  <div className="notice-item">Weekly report is ready</div>
                  <div className="notice-item">Meeting in 15 mins</div>
                </div>
              )}
            </div>
            <div className="top-avatar">DR</div>
          </div>
        </header>
        <div className="content">
          <section className="welcome-row"><div><div className="eyebrow">MONDAY, NOVEMBER 30, 2026</div><h1>Good afternoon, Dhvani <span>✦</span></h1><p>Here's what's happening across your workspace today.</p></div><button className="primary-button"><Plus size={17}/> Create new</button></section>
          <section className="stats-grid">
            <Stat title="Total projects" value="12" change="+2 this month" icon={FolderKanban} tone="purple"/>
            <Stat title="Tasks completed" value="48" change="+12.8% this week" icon={CheckSquare} tone="green"/>
            <Stat title="Team members" value="08" change="Across 3 teams" icon={Users} tone="blue"/>
            <Stat title="Hours tracked" value="164.5" change="+8.4% this month" icon={Clock3} tone="orange"/>
          </section>
          <section className="section-grid">
            <div className="panel projects-panel"><div className="panel-heading"><div><h2>Active projects</h2><p>Keep track of your team's progress</p></div><button className="text-button" onClick={() => setActive("Projects")}>View all <ArrowUpRight size={15}/></button></div><div className="project-list">{projects.map(p => <div className="project-row" key={p.name}><div className={`project-icon ${p.color}`}><FolderKanban size={18}/></div><div className="project-info"><div className="project-title"><strong>{p.name}</strong><span>{p.status}</span></div><small>{p.team} · Due {p.due}</small><div className="progress-track"><div className={`progress-fill ${p.color}`} style={{width: loaded ? `${p.progress}%` : `0%`}}/></div></div><strong className="progress-value">{p.progress}%</strong></div>)}</div></div>
            <div className="panel activity-panel"><div className="panel-heading"><div><h2>Workspace activity</h2><p>Recent team updates</p></div><button className="more-button"><MoreHorizontal size={19}/></button></div><div className="activity-list"><Activity initials="AM" tone="lavender" name="Aarav Mehta" action="completed a task in" target="Website Redesign" time="12 min ago"/><Activity initials="RK" tone="mint" name="Riya Kapoor" action="uploaded new files to" target="Mobile Application" time="1 hour ago"/><Activity initials="JD" tone="peach" name="Jay Desai" action="commented on" target="Customer Portal" time="3 hours ago"/><Activity initials="SK" tone="blue" name="Sneha Shah" action="joined the" target="Studio Workspace" time="Yesterday"/></div></div>
          </section>
          <section className="panel tasks-panel"><div className="panel-heading"><div><h2>My tasks</h2><p>Stay on top of your priorities</p></div><button className="text-button" onClick={() => setActive("My Tasks")}>See all tasks <ArrowUpRight size={15}/></button></div><div className="table-wrap"><table><thead><tr><th>TASK NAME</th><th>PROJECT</th><th>ASSIGNEE</th><th>DUE DATE</th><th>STATUS</th><th/></tr></thead><tbody>{tasks.map(t => <tr key={t.id}><td><button className={`task-check ${t.done ? 'done' : ''}`} onClick={() => toggleTask(t.id)}>{t.done ? '✓' : ''}</button><strong className={t.done ? 'strike' : ''}>{t.title}</strong></td><td>{t.project}</td><td><span className="assignee">{t.assignee}</span></td><td>{t.due}</td><td><span className={`status ${t.color}`}>{t.status}</span></td><td><button className="more-button"><MoreHorizontal size={17}/></button></td></tr>)}</tbody></table></div></section>
          <footer>© 2026 Nexus Workspace <span>Made for focused teams.</span></footer>
        </div>
      </main>
    </div>
  );
}
function Stat({title,value,change,icon:Icon,tone}) {
  const animatedValue = useCountUp(value, 1000);
  return <div className="stat-card"><div className={`stat-icon ${tone}`}><Icon size={18}/></div><span className="stat-title">{title}</span><strong className="stat-value">{animatedValue}</strong><small>{change}</small></div>;
}
function Activity({initials,tone,name,action,target,time}) { return <div className="activity-item"><div className={`activity-avatar ${tone}`}>{initials}</div><div className="activity-copy"><p><strong>{name}</strong> {action} <b>{target}</b></p><small>{time}</small></div></div>; }
export default App;