import http.server
import socketserver
import json
import sqlite3
import urllib.parse
import os
import sys

PORT = 8080
DB_PATH = 'cloudplay.db'

class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/':
            self.send_response(200)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            self.wfile.write(HTML_CONTENT.encode('utf-8'))
        elif self.path == '/api/status':
            try:
                conn = sqlite3.connect(DB_PATH)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                # Get cache size
                try:
                    cursor.execute("SELECT SUM(block_size) FROM cache_blocks")
                    cache_used = cursor.fetchone()[0] or 0
                except:
                    cache_used = 0
                
                # Get games
                try:
                    cursor.execute("SELECT * FROM games")
                    games = [dict(row) for row in cursor.fetchall()]
                except:
                    games = []
                
                conn.close()

                data = {
                    "cache_used_bytes": cache_used,
                    "cache_used_human": f"{cache_used/1024/1024:.2f} MB",
                    "games": games
                }
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(data).encode('utf-8'))
            except Exception as e:
                self.send_error(500, str(e))
                
        elif self.path.startswith('/api/sync/'):
            game_name = urllib.parse.unquote(self.path.split('/')[-1])
            response = {"ok": True, "message": f"Sync triggered for {game_name}. (Simulated)"}
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(response).encode('utf-8'))
        else:
            self.send_error(404)

    def log_message(self, format, *args):
        sys.stdout.write("[dashboard] " + (format % args) + "\n")

HTML_CONTENT = """
<!DOCTYPE html>
<html>
<head>
    <title>CloudPlay X Linux</title>
    <style>
        body { font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color: #1e1e1e; color: #fff; margin: 0; padding: 30px; }
        .header { margin-bottom: 30px; }
        .header h1 { margin: 0; font-size: 28px; }
        .header p { color: #aaa; margin: 5px 0 0 0; }
        .cards { display: flex; gap: 20px; margin-bottom: 30px; }
        .card { background-color: #2d2d2d; padding: 20px; border-radius: 8px; flex: 1; box-shadow: 0 4px 6px rgba(0,0,0,0.3); }
        .card h3 { margin-top: 0; color: #aaa; font-size: 14px; letter-spacing: 1px; }
        .card p { font-size: 32px; font-weight: bold; margin: 0; color: #4CAF50; }
        table { width: 100%; border-collapse: collapse; background-color: #2d2d2d; border-radius: 8px; overflow: hidden; }
        th, td { padding: 15px; text-align: left; border-bottom: 1px solid #444; }
        th { background-color: #333; font-weight: normal; color: #aaa; }
        button { background-color: #4CAF50; color: white; border: none; padding: 8px 16px; border-radius: 4px; cursor: pointer; font-weight: bold; }
        button:hover { background-color: #45a049; }
    </style>
</head>
<body>
    <div class="header">
        <h1>CloudPlay X Linux</h1>
        <p>Remote cache dashboard - lightweight local UI</p>
    </div>
    <div class="cards">
        <div class="card">
            <h3>CACHE USED</h3>
            <p id="cache-size">-</p>
        </div>
        <div class="card">
            <h3>GAME LIBRARY</h3>
            <p id="game-count">-</p>
        </div>
    </div>
    <table>
        <thead>
            <tr>
                <th>Game Name</th>
                <th>Cloud Path</th>
                <th>Action</th>
            </tr>
        </thead>
        <tbody id="game-list">
            <tr><td colspan="3">Loading data...</td></tr>
        </tbody>
    </table>

    <script>
        async function fetchStatus() {
            try {
                const res = await fetch('/api/status');
                const data = await res.json();
                
                document.getElementById('cache-size').innerText = data.cache_used_human;
                document.getElementById('game-count').innerText = data.games.length;

                const tbody = document.getElementById('game-list');
                tbody.innerHTML = '';
                
                if(data.games.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="3" style="text-align:center; color:#aaa;">No games added yet. Use the CLI to add games.</td></tr>';
                } else {
                    data.games.forEach(game => {
                        const tr = document.createElement('tr');
                        tr.innerHTML = `
                            <td>${game.name}</td>
                            <td style="color:#888;">${game.cloud_path}</td>
                            <td><button onclick="syncGame('${game.name}')">Sync Files</button></td>
                        `;
                        tbody.appendChild(tr);
                    });
                }
            } catch(e) {
                console.error("Error fetching status:", e);
            }
        }

        async function syncGame(name) {
            try {
                const res = await fetch('/api/sync/' + encodeURIComponent(name));
                const data = await res.json();
                alert("Result: " + data.message);
            } catch(e) {
                alert("Sync failed");
            }
        }

        window.onload = () => {
            fetchStatus();
            setInterval(fetchStatus, 5000);
        };
    </script>
</body>
</html>
"""

def main():
    with socketserver.TCPServer(("", PORT), DashboardHandler) as httpd:
        print(f"CloudPlay X Linux dashboard running at http://127.0.0.1:{PORT}/")
        print(f"Database: {os.path.abspath(DB_PATH)}")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nDashboard stopped.")

if __name__ == "__main__":
    main()