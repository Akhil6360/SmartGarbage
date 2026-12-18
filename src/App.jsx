
import "./App.css";

function App() {
  return (
    <div className="dashboard">

      {/* Sidebar */}
      <aside className="sidebar">
        <div className="logo">
          <span className="logo-icon">♻</span>
          <div>
            <h2>EcoTrack</h2>
            <small>SMART WASTE SYSTEM</small>
          </div>
        </div>

        <p className="menu-label">MAIN MENU</p>

        <nav>
          <a className="active" href="#dashboard">▦ Dashboard</a>
          <a href="#bins">🗑 Bin Monitoring</a>
          <a href="#collections">🚛 Collections</a>
          <a href="#complaints">📋 Complaints</a>
          <a href="#alerts">🔔 Alerts</a>
          <a href="#workers">👷 Workers</a>
          <a href="#reports">📊 Reports</a>
        </nav>

        <div className="sidebar-bottom">
          <div className="admin-profile">
            <div className="avatar">A</div>
            <div>
              <strong>Administrator</strong>
              <small>System Admin</small>
            </div>
          </div>
        </div>
      </aside>

      {/* Main Content */}
      <main className="main-content">

        <header className="topbar">
          <div>
            <h1>Dashboard Overview</h1>
            <p>Welcome back! Here's what's happening today.</p>
          </div>

          <div className="top-actions">
            <span className="live-status">
              <span className="live-dot"></span> System Online
            </span>
            <button className="notification">♧</button>
          </div>
        </header>

        {/* Statistics */}
        <section className="stats-grid">

          <div className="stat-card">
            <div className="stat-icon green">🗑</div>
            <p>Total Smart Bins</p>
            <h2>24</h2>
            <small>Registered bins</small>
          </div>

          <div className="stat-card">
            <div className="stat-icon orange">⚠</div>
            <p>Nearly Full Bins</p>
            <h2>05</h2>
            <small>Needs attention</small>
          </div>

          <div className="stat-card">
            <div className="stat-icon red">♻</div>
            <p>Full Bins</p>
            <h2>03</h2>
            <small>Collection required</small>
          </div>

          <div className="stat-card">
            <div className="stat-icon blue">🚛</div>
            <p>Collections Today</p>
            <h2>12</h2>
            <small>Demo statistics</small>
          </div>

        </section>

        {/* Monitoring and Alerts */}
        <section className="content-grid">

          <div className="panel monitoring" id="bins">
            <div className="panel-heading">
              <div>
                <h2>Smart Bin Monitoring</h2>
                <p>Current bin fill levels</p>
              </div>
              <span className="live-tag">● LIVE DEMO</span>
            </div>

            <div className="bin-list">

              <div className="bin-item">
                <div className="bin-info">
                  <div>
                    <strong>Bin #001</strong>
                    <small>College Main Block</small>
                  </div>
                  <strong>92%</strong>
                </div>
                <div className="progress">
                  <div className="progress-fill red-fill" style={{width:"92%"}}></div>
                </div>
                <span className="status full">FULL</span>
              </div>

              <div className="bin-item">
                <div className="bin-info">
                  <div>
                    <strong>Bin #002</strong>
                    <small>College Canteen</small>
                  </div>
                  <strong>75%</strong>
                </div>
                <div className="progress">
                  <div className="progress-fill orange-fill" style={{width:"75%"}}></div>
                </div>
                <span className="status nearly">NEARLY FULL</span>
              </div>

              <div className="bin-item">
                <div className="bin-info">
                  <div>
                    <strong>Bin #003</strong>
                    <small>Library Entrance</small>
                  </div>
                  <strong>38%</strong>
                </div>
                <div className="progress">
                  <div className="progress-fill green-fill" style={{width:"38%"}}></div>
                </div>
                <span className="status normal">NORMAL</span>
              </div>

            </div>
          </div>

          <div className="panel alerts" id="alerts">
            <div className="panel-heading">
              <div>
                <h2>Recent Alerts</h2>
                <p>Important notifications</p>
              </div>
              <span className="alert-count">3</span>
            </div>

            <div className="alert-item">
              <span className="alert-symbol red-symbol">!</span>
              <div>
                <strong>Bin #001 is Full</strong>
                <p>Main Block · 92% capacity</p>
                <small>Demo notification</small>
              </div>
            </div>

            <div className="alert-item">
              <span className="alert-symbol orange-symbol">!</span>
              <div>
                <strong>Bin #002 Nearly Full</strong>
                <p>Canteen · 75% capacity</p>
                <small>Demo notification</small>
              </div>
            </div>

            <div className="alert-item">
              <span className="alert-symbol blue-symbol">i</span>
              <div>
                <strong>Collection Pending</strong>
                <p>3 bins need attention</p>
                <small>Demo notification</small>
              </div>
            </div>
          </div>

        </section>

        {/* Collection Table */}
        <section className="panel collection-panel" id="collections">
          <div className="panel-heading">
            <div>
              <h2>Recent Collection Activity</h2>
              <p>Overview of collection operations</p>
            </div>
            <button className="view-button">View All →</button>
          </div>

          <div className="table-wrapper">
            <table>
              <thead>
                <tr>
                  <th>BIN ID</th>
                  <th>LOCATION</th>
                  <th>FILL LEVEL</th>
                  <th>STATUS</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>#001</td>
                  <td>Main Block</td>
                  <td>92%</td>
                  <td><span className="status full">Collection Needed</span></td>
                </tr>
                <tr>
                  <td>#002</td>
                  <td>Canteen</td>
                  <td>75%</td>
                  <td><span className="status nearly">Nearly Full</span></td>
                </tr>
                <tr>
                  <td>#003</td>
                  <td>Library</td>
                  <td>38%</td>
                  <td><span className="status normal">Normal</span></td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>

        <footer>
          EcoTrack Smart Waste Management System · Project Dashboard
        </footer>

      </main>
    </div>
  );
}

export default App;
