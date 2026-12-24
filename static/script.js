(function () {
    "use strict";

    // Theme Switching
    function currentTheme() {
        return document.documentElement.getAttribute("data-theme") || "light";
    }

    function applyTheme(theme) {
        document.documentElement.setAttribute("data-theme", theme);
        try {
            localStorage.setItem("fp-theme", theme);
        } catch (e) {}

        var icon = document.getElementById("themeIcon");
        var label = document.getElementById("themeLabel");
        if (icon) {
            icon.className = theme === "dark" ? "fa-solid fa-sun" : "fa-solid fa-moon";
        }
        if (label) {
            label.textContent = theme === "dark" ? "Light Mode" : "Dark Mode";
        }
    }

    function toggleTheme() {
        applyTheme(currentTheme() === "dark" ? "light" : "dark");
    }

    document.addEventListener("DOMContentLoaded", function () {
        applyTheme(currentTheme());

        var toggleBtn = document.getElementById("themeToggle");
        var mobileToggleBtn = document.getElementById("mobileThemeToggle");
        if (toggleBtn) toggleBtn.addEventListener("click", toggleTheme);
        if (mobileToggleBtn) mobileToggleBtn.addEventListener("click", toggleTheme);

        // Mobile Sidebar Drawer
        var sidebar = document.getElementById("sidebar");
        var backdrop = document.getElementById("sidebarBackdrop");
        var openBtn = document.getElementById("openSidebarBtn");
        var closeBtn = document.getElementById("closeSidebarBtn");

        function setSidebar(open) {
            if (!sidebar || !backdrop) return;
            sidebar.classList.toggle("open", open);
            backdrop.classList.toggle("open", open);
        }

        if (openBtn) openBtn.addEventListener("click", function () { setSidebar(true); });
        if (closeBtn) closeBtn.addEventListener("click", function () { setSidebar(false); });
        if (backdrop) backdrop.addEventListener("click", function () { setSidebar(false); });

        // Live Smart Category Auto-Suggestion
        document.querySelectorAll("[data-smart-form]").forEach(function (form) {
            var descInput = form.querySelector("[data-smart-desc]");
            var typeSelect = form.querySelector("[data-smart-type]");
            var catSelect = form.querySelector("[data-smart-cat]");
            var badge = document.getElementById("smartSuggestBadge");
            var badgeText = document.getElementById("smartSuggestText");
            var timer = null;

            if (!descInput || !typeSelect || !catSelect) return;

            function fetchSuggestion() {
                var desc = descInput.value.trim();
                if (desc.length < 3) {
                    if (badge) badge.hidden = true;
                    return;
                }
                var url = "/api/suggest-category?description=" + encodeURIComponent(desc) +
                          "&type=" + encodeURIComponent(typeSelect.value);

                fetch(url)
                    .then(function (r) { return r.ok ? r.json() : null; })
                    .then(function (data) {
                        if (!data || !data.category) return;
                        if (badge && badgeText) {
                            badgeText.textContent = "Suggested: " + data.category + " (" + data.reason + ")";
                            badge.hidden = false;
                        }
                    })
                    .catch(function () {});
            }

            descInput.addEventListener("input", function () {
                clearTimeout(timer);
                timer = setTimeout(fetchSuggestion, 260);
            });
            typeSelect.addEventListener("change", fetchSuggestion);
        });

        // Subtle loading indicator on POST forms to prevent duplicate submits
        document.querySelectorAll('form[method="POST"]').forEach(function (form) {
            form.addEventListener("submit", function (e) {
                if (e.defaultPrevented) return;
                var submitter = e.submitter || form.querySelector('button[type="submit"]');
                if (submitter && !submitter.classList.contains("is-loading")) {
                    submitter.classList.add("is-loading");
                }
            });
        });
    });

    // Shared Chart.js Options Helper
    window.FinPulseCharts = {
        getPalette: function () {
            var styles = getComputedStyle(document.documentElement);
            return {
                text: styles.getPropertyValue("--text-muted").trim() || "#64748b",
                grid: styles.getPropertyValue("--grid-line").trim() || "rgba(148,163,184,0.2)",
                surface: styles.getPropertyValue("--surface").trim() || "#ffffff"
            };
        },
        baseOptions: function (palette) {
            return {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: "index", intersect: false },
                plugins: {
                    legend: {
                        labels: {
                            color: palette.text,
                            usePointStyle: true,
                            boxWidth: 8
                        }
                    },
                    tooltip: {
                        callbacks: {
                            label: function (ctx) {
                                var val = Number(ctx.raw || 0);
                                var sym = window.APP_CURRENCY_SYMBOL || "₹";
                                var loc = window.APP_CURRENCY_CODE === "INR" ? "en-IN" : "en-US";
                                return ctx.dataset.label + ": " + sym + val.toLocaleString(loc, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
                            }
                        }
                    }
                },
                scales: {
                    x: {
                        ticks: { color: palette.text },
                        grid: { display: false }
                    },
                    y: {
                        ticks: {
                            color: palette.text,
                            callback: function (v) {
                                var loc = window.APP_CURRENCY_CODE === "INR" ? "en-IN" : "en-US";
                                return (window.APP_CURRENCY_SYMBOL || "₹") + Number(v).toLocaleString(loc);
                            }
                        },
                        grid: { color: palette.grid }
                    }
                }
            };
        },
        doughnutOptions: function (palette) {
            return {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: {
                        position: "bottom",
                        labels: {
                            color: palette.text,
                            usePointStyle: true,
                            padding: 14
                        }
                    },
                    tooltip: {
                        callbacks: {
                            label: function (ctx) {
                                var val = Number(ctx.raw || 0);
                                var sym = window.APP_CURRENCY_SYMBOL || "₹";
                                var loc = window.APP_CURRENCY_CODE === "INR" ? "en-IN" : "en-US";
                                return ctx.label + ": " + sym + val.toLocaleString(loc, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
                            }
                        }
                    }
                }
            };
        }
    };
})();
