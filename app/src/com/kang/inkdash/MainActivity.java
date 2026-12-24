package com.kang.inkdash;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.net.Uri;
import android.os.Bundle;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.ArrayAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.Spinner;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

public class MainActivity extends Activity implements View.OnClickListener {

    private View setupPanel;
    private View dashPanel;
    private View formView;
    private WebView webView;
    private LinearLayout channelList;
    private Spinner kindSpinner;
    private JSONArray channels = new JSONArray();
    private String active = "";
    private int editing = -1;
    private View loadingPanel;
    private String appView = "cards";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);
        setupPanel = findViewById(R.id.setup_panel);
        dashPanel = findViewById(R.id.dash_panel);
        formView = findViewById(R.id.channel_form);
        channelList = findViewById(R.id.channel_list);
        webView = findViewById(R.id.webview);
        loadingPanel = findViewById(R.id.loading_panel);
        kindSpinner = findViewById(R.id.kind_spinner);
        ArrayAdapter<String> kinds = new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_item, new String[]{"WiFi / 局域网", "蓝牙 PAN"});
        kinds.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item);
        kindSpinner.setAdapter(kinds);

        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setCacheMode(WebSettings.LOAD_DEFAULT);
        ws.setTextZoom(100);
        webView.setWebViewClient(new InkWebViewClient());
        webView.addJavascriptInterface(new Bridge(), "Android");
        webView.setOnLongClickListener(v -> {
            showManager();
            return true;
        });

        findViewById(R.id.save_btn).setOnClickListener(this);
        findViewById(R.id.cancel_btn).setOnClickListener(this);
        findViewById(R.id.add_btn).setOnClickListener(this);
        findViewById(R.id.bar_debug).setOnClickListener(this);
        findViewById(R.id.bar_cards).setOnClickListener(this);
        findViewById(R.id.bar_settings).setOnClickListener(this);
        appView = "debug".equals(sp().getString("app_view", "cards")) ? "debug" : "cards";
        highlightBar();
        loadChannels();
    }

    @Override
    public void onClick(View v) {
        int id = v.getId();
        if (id == R.id.save_btn) {
            saveChannel();
        } else if (id == R.id.cancel_btn) {
            formView.setVisibility(View.GONE);
        } else if (id == R.id.bar_settings) {
            showManager();
        } else if (id == R.id.bar_debug) {
            switchView("debug");
        } else if (id == R.id.bar_cards) {
            switchView("cards");
        } else if (id == R.id.add_btn) {
            editing = -1;
            ((EditText) findViewById(R.id.name_input)).setText("");
            kindSpinner.setSelection(0);
            ((EditText) findViewById(R.id.host_input)).setText("");
            ((EditText) findViewById(R.id.port_input)).setText("7788");
            ((EditText) findViewById(R.id.token_input)).setText("");
            formView.setVisibility(View.VISIBLE);
        }
    }

    // 底栏视图切换只作用于本机 App，不改 daemon 配置与浏览器默认视图
    private void switchView(String view) {
        appView = view;
        sp().edit().putString("app_view", view).apply();
        if (setupPanel.getVisibility() == View.VISIBLE) {
            // 设置页点调试/卡片：有可用渠道就回看板，否则留在设置页
            if (activeChannel() != null) enterDash();
            else highlightBar();
            return;
        }
        highlightBar();
        webView.evaluateJavascript("if(window.setView)setView('" + view + "')", null);
    }

    private void highlightBar() {
        Button cards = findViewById(R.id.bar_cards);
        Button debug = findViewById(R.id.bar_debug);
        Button settings = findViewById(R.id.bar_settings);
        boolean onSettings = setupPanel.getVisibility() == View.VISIBLE;
        boolean onCards = !onSettings && "cards".equals(appView);
        boolean onDebug = !onSettings && "debug".equals(appView);
        setBarKey(cards, onCards);
        setBarKey(debug, onDebug);
        setBarKey(settings, onSettings);
    }

    private static void setBarKey(Button b, boolean on) {
        b.setBackgroundColor(on ? 0xFF000000 : 0xFFFFFFFF);
        b.setTextColor(on ? 0xFFFFFFFF : 0xFF000000);
    }

    private void hideSystemBars() {
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideSystemBars();
    }

    // ------------------------------------------------------------ channels

    private SharedPreferences sp() {
        return getSharedPreferences("inkdash", MODE_PRIVATE);
    }

    private void loadChannels() {
        SharedPreferences sp = sp();
        String raw = sp.getString("channels", "");
        if (raw.isEmpty()) {
            String host = sp.getString("host", "");
            if (!host.isEmpty()) {
                JSONObject c = new JSONObject();
                try {
                    c.put("name", "WiFi");
                    c.put("kind", "wifi");
                    c.put("host", host);
                    c.put("port", sp.getInt("port", 7788));
                    c.put("token", sp.getString("token", ""));
                } catch (org.json.JSONException ignored) {
                }
                channels.put(c);
                active = "WiFi";
                persist();
            }
        } else {
            try {
                channels = new JSONArray(raw);
            } catch (org.json.JSONException e) {
                channels = new JSONArray();
            }
            active = sp.getString("active", "");
        }
        if (activeChannel() == null && channels.length() > 0) {
            active = nameAt(0);
        }
    }

    private void persist() {
        sp().edit().putString("channels", channels.toString()).putString("active", active).apply();
    }

    private String nameAt(int i) {
        try {
            return channels.getJSONObject(i).getString("name");
        } catch (org.json.JSONException e) {
            return "";
        }
    }

    private JSONObject activeChannel() {
        for (int i = 0; i < channels.length(); i++) {
            try {
                JSONObject c = channels.getJSONObject(i);
                if (c.getString("name").equals(active)) return c;
            } catch (org.json.JSONException ignored) {
            }
        }
        return null;
    }

    private static String kindLabel(String kind) {
        return "bt".equals(kind) ? "蓝牙" : "WiFi";
    }

    private void showManager() {
        loadingPanel.setVisibility(View.GONE);
        setupPanel.setVisibility(View.VISIBLE);
        dashPanel.setVisibility(View.GONE);
        formView.setVisibility(View.GONE);
        highlightBar();
        renderList();
    }

    private void renderList() {
        channelList.removeAllViews();
        for (int i = 0; i < channels.length(); i++) {
            final int idx = i;
            JSONObject c;
            try {
                c = channels.getJSONObject(i);
            } catch (org.json.JSONException e) {
                continue;
            }
            LinearLayout row = new LinearLayout(this);
            row.setOrientation(LinearLayout.HORIZONTAL);
            row.setPadding(dp(8), dp(8), dp(8), dp(8));
            row.setBackgroundResource(R.drawable.row_bg);
            LinearLayout.LayoutParams rowLp = new LinearLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT);
            rowLp.setMargins(0, 0, 0, dp(10));
            row.setLayoutParams(rowLp);
            TextView info = new TextView(this);
            info.setTextSize(13);
            info.setTextColor(0xFF000000);
            String mark = c.optString("name").equals(active) ? "● " : "○ ";
            info.setText(mark + c.optString("name") + " · " + kindLabel(c.optString("kind"))
                    + " · " + c.optString("host") + ":" + c.optInt("port", 7788));
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                    0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f);
            info.setLayoutParams(lp);
            row.addView(info);
            row.addView(rowButton("使用", true, v -> {
                active = nameAt(idx);
                persist();
                enterDash();
            }));
            row.addView(rowButton("编辑", false, v -> {
                editing = idx;
                try {
                    JSONObject e = channels.getJSONObject(idx);
                    ((EditText) findViewById(R.id.name_input)).setText(e.optString("name"));
                    kindSpinner.setSelection("bt".equals(e.optString("kind")) ? 1 : 0);
                    ((EditText) findViewById(R.id.host_input)).setText(e.optString("host"));
                    ((EditText) findViewById(R.id.port_input)).setText(String.valueOf(e.optInt("port", 7788)));
                    ((EditText) findViewById(R.id.token_input)).setText(e.optString("token"));
                } catch (org.json.JSONException ignored) {
                }
                formView.setVisibility(View.VISIBLE);
            }));
            row.addView(rowButton("删除", false, v -> confirmDelete(idx)));
            channelList.addView(row);
        }
        if (channels.length() == 0) {
            TextView empty = new TextView(this);
            empty.setTextSize(14);
            empty.setText("还没有渠道，点「新增渠道」添加 WiFi 或蓝牙连接");
            channelList.addView(empty);
        }
    }

    private Button rowButton(String text, boolean primary, View.OnClickListener listener) {
        Button b = new Button(this);
        b.setText(text);
        b.setTextSize(12);
        b.setPadding(dp(12), dp(6), dp(12), dp(6));
        b.setMinimumWidth(0);
        b.setMinimumHeight(0);
        b.setBackgroundResource(primary ? R.drawable.btn_primary : R.drawable.btn_outline);
        b.setTextColor(primary ? 0xFFFFFFFF : 0xFF000000);
        b.setOnClickListener(listener);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT);
        lp.setMargins(dp(4), 0, 0, 0);
        b.setLayoutParams(lp);
        return b;
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private void confirmDelete(int idx) {
        String name = nameAt(idx);
        new AlertDialog.Builder(this)
                .setMessage("删除渠道「" + name + "」？")
                .setPositiveButton("删除", (d, w) -> {
                    channels.remove(idx);
                    if (active.equals(name)) active = channels.length() > 0 ? nameAt(0) : "";
                    persist();
                    renderList();
                })
                .setNegativeButton("取消", null)
                .show();
    }

    private void saveChannel() {
        String name = ((EditText) findViewById(R.id.name_input)).getText().toString().trim();
        String host = ((EditText) findViewById(R.id.host_input)).getText().toString().trim();
        String token = ((EditText) findViewById(R.id.token_input)).getText().toString().trim();
        TextView hint = findViewById(R.id.setup_hint);
        if (name.isEmpty() || host.isEmpty()) {
            hint.setText("渠道名和电脑 IP 必填（电脑上执行 inkdashd.py show / ips 查看）");
            return;
        }
        int port = 7788;
        try {
            port = Integer.parseInt(((EditText) findViewById(R.id.port_input)).getText().toString().trim());
        } catch (NumberFormatException ignored) {
        }
        for (int i = 0; i < channels.length(); i++) {
            if (i != editing && nameAt(i).equals(name)) {
                hint.setText("渠道名「" + name + "」已存在，换个名字");
                return;
            }
        }
        JSONObject c = new JSONObject();
        try {
            c.put("name", name);
            c.put("kind", kindSpinner.getSelectedItemPosition() == 1 ? "bt" : "wifi");
            c.put("host", host);
            c.put("port", port);
            c.put("token", token);
        } catch (org.json.JSONException ignored) {
        }
        if (editing >= 0 && editing < channels.length()) {
            try {
                channels.put(editing, c);
            } catch (org.json.JSONException ignored) {
            }
        } else {
            channels.put(c);
        }
        active = name;
        persist();
        hint.setText("电脑上执行 python3 inkdashd.py show 查看 IP 与 token；ips 查看各网卡地址");
        enterDash();
    }

    private void enterDash() {
        setupPanel.setVisibility(View.GONE);
        dashPanel.setVisibility(View.VISIBLE);
        highlightBar();
        loadDash();
    }

    private void loadDash() {
        JSONObject c = activeChannel();
        if (c == null) {
            showManager();
            return;
        }
        ((TextView) findViewById(R.id.loading_sub)).setText("正在连接 · " + c.optString("name")
                + "（" + c.optString("host") + ":" + c.optInt("port", 7788) + "）");
        loadingPanel.setVisibility(View.VISIBLE);
        String url = "http://" + c.optString("host") + ":" + c.optInt("port", 7788)
                + "/?t=" + Uri.encode(c.optString("token"))
                + "&view=" + appView
                + "&ch=" + Uri.encode(c.optString("name"));
        webView.loadUrl(url);
    }

    // ------------------------------------------------------- error fallback

    private class InkWebViewClient extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, String url) {
            view.loadUrl(url);
            return true;
        }

        @Override
        public void onPageFinished(WebView view, String url) {
            if (url.startsWith("http")) {
                loadingPanel.setVisibility(View.GONE);
            }
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
            if (request.isForMainFrame()) {
                showError(reasonTitle(error.getErrorCode()), reasonDetail(error.getErrorCode()));
            }
        }

        @Override
        public void onReceivedHttpError(WebView view, WebResourceRequest request, WebResourceResponse response) {
            if (!request.isForMainFrame()) return;
            int code = response.getStatusCode();
            if (code == 401) {
                showError("token 不正确", "电脑拒绝了这块电纸书的令牌。电脑端执行 inkdashd.py show 查看当前 token，在渠道管理里更新；或重置：inkdashd.py token。");
            } else if (code >= 400) {
                showError("电脑端返回错误 " + code, "daemon 在跑但响应异常，查看电脑端 /tmp/inkdashd.log 或终端输出。");
            }
        }
    }

    private static String reasonTitle(int code) {
        switch (code) {
            case WebViewClient.ERROR_HOST_LOOKUP:
                return "找不到这个地址";
            case WebViewClient.ERROR_TIMEOUT:
                return "连接超时";
            case WebViewClient.ERROR_CONNECT:
            case WebViewClient.ERROR_IO:
                return "连不上电脑";
            default:
                return "连接失败";
        }
    }

    private static String reasonDetail(int code) {
        switch (code) {
            case WebViewClient.ERROR_HOST_LOOKUP:
                return "渠道里填的主机名或 IP 无法解析，检查是否填错。";
            case WebViewClient.ERROR_TIMEOUT:
                return "电脑没有应答：可能不在同一网络、电脑休眠，或防火墙拦截。";
            case WebViewClient.ERROR_CONNECT:
            case WebViewClient.ERROR_IO:
                return "网络可达但服务没响应：多半是 daemon 没在跑，或 IP/端口不对。这是连接问题，不是看板坏了。";
            default:
                return "网络或服务异常，按下面清单排查后重试。";
        }
    }

    private void showError(String title, String detail) {
        loadingPanel.setVisibility(View.GONE);
        JSONObject c = activeChannel();
        String ch = c == null ? "未配置" : c.optString("name") + "（" + kindLabel(c.optString("kind"))
                + "）→ " + c.optString("host") + ":" + c.optInt("port", 7788);
        // CSS 里有字面 %，String.format 会把它当格式符抛异常，改用占位符替换
        String html = ERROR_HTML.replace("__TITLE__", title)
                .replace("__DETAIL__", detail)
                .replace("__CH__", ch);
        webView.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    private static final String ERROR_HTML = "<!doctype html><html><head><meta charset=\"utf-8\">"
            + "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            + "<style>body{margin:0;background:#fff;color:#000;font-family:sans-serif;padding:24px;"
            + "height:100vh;box-sizing:border-box;display:flex;align-items:center;justify-content:center}"
            + ".box{width:100%;max-width:520px}"
            + "h1{font-size:24px;margin:0;border-bottom:3px solid #000;padding-bottom:10px;text-align:center}"
            + ".why{font-size:15px;margin:12px 0;line-height:1.6;text-align:center}"
            + "ul{font-size:14px;line-height:1.9;padding-left:20px;margin:8px 0}"
            + ".btns a{display:block;border:2px solid #000;text-align:center;padding:12px;margin:10px 0;"
            + "font-size:16px;font-weight:700;color:#000;text-decoration:none}"
            + ".btns a.main{background:#000;color:#fff}"
            + ".ch{font-size:12px;margin-top:14px;border-top:1px solid #000;padding-top:8px;text-align:center}</style></head><body>"
            + "<div class=\"box\"><h1>__TITLE__</h1><div class=\"why\">__DETAIL__</div>"
            + "<ul><li>电脑是否开机、daemon 是否在跑：python3 inkdashd.py serve</li>"
            + "<li>WiFi 渠道：电纸书与电脑是否在同一局域网</li>"
            + "<li>蓝牙渠道：是否已配对并开启蓝牙 PAN 共享</li>"
            + "<li>IP / 端口 / token：电脑端 inkdashd.py show 与 ips 核对</li></ul>"
            + "<div class=\"btns\">"
            + "<a class=\"main\" href=\"#\" onclick=\"Android.retry();return false\">重试连接</a>"
            + "<a href=\"#\" onclick=\"Android.pickChannel();return false\">切换渠道</a>"
            + "<a href=\"#\" onclick=\"Android.openSettings();return false\">渠道管理</a></div>"
            + "<div class=\"ch\">当前渠道：__CH__</div></div></body></html>";

    public class Bridge {
        @JavascriptInterface
        public void retry() {
            runOnUiThread(() -> loadDash());
        }

        @JavascriptInterface
        public void openSettings() {
            runOnUiThread(() -> showManager());
        }

        @JavascriptInterface
        public void pickChannel() {
            runOnUiThread(() -> {
                if (channels.length() == 0) {
                    showManager();
                    return;
                }
                String[] names = new String[channels.length()];
                for (int i = 0; i < names.length; i++) names[i] = nameAt(i);
                new AlertDialog.Builder(MainActivity.this)
                        .setTitle("切换到哪个渠道？")
                        .setItems(names, (d, which) -> {
                            active = names[which];
                            persist();
                            enterDash();
                        })
                        .show();
            });
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        webView.onResume();
        hideSystemBars();
        if (channels.length() == 0) {
            showManager();
        } else {
            enterDash();
        }
    }

    @Override
    protected void onPause() {
        webView.onPause();
        super.onPause();
    }
}