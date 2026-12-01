// Copy buttons for the command blocks. Nothing else runs on this page.
(function () {
  if (!navigator.clipboard || !window.isSecureContext) return;
  document.querySelectorAll(".code").forEach(function (block) {
    var code = block.querySelector("code");
    if (!code) return;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "copy";
    btn.textContent = "Copy";
    btn.setAttribute("aria-label", "Copy command");
    btn.addEventListener("click", function () {
      var text = code.textContent.replace(/\s+#.*$/gm, "").trim();
      navigator.clipboard.writeText(text).then(function () {
        btn.textContent = "Copied";
        setTimeout(function () { btn.textContent = "Copy"; }, 1600);
      }, function () {
        btn.textContent = "Select and copy";
      });
    });
    block.appendChild(btn);
  });
})();
