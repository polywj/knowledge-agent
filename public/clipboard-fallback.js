// Fallback ClipboardItem and navigator.clipboard implementation for non-secure
// HTTP contexts (e.g. LAN IP access), where browsers omit the Async Clipboard API.
(function () {
  "use strict";

  if (typeof window === "undefined") {
    return;
  }

  function readBlobAsText(blob) {
    if (typeof blob === "string") {
      return Promise.resolve(blob);
    }
    if (blob && typeof blob.text === "function") {
      return blob.text();
    }
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () {
        resolve(String(reader.result || ""));
      };
      reader.onerror = function () {
        reject(reader.error || new Error("Failed to read clipboard blob"));
      };
      reader.readAsText(blob);
    });
  }

  function copyViaExecCommand(plainText, htmlText) {
    var selection = window.getSelection ? window.getSelection() : null;
    var savedRanges = [];
    if (selection) {
      for (var i = 0; i < selection.rangeCount; i += 1) {
        savedRanges.push(selection.getRangeAt(i).cloneRange());
      }
    }
    var activeElement = document.activeElement;

    var textarea = document.createElement("textarea");
    textarea.value = plainText || " ";
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.top = "-9999px";
    textarea.style.left = "-9999px";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);

    function onCopy(event) {
      if (!event.clipboardData) {
        return;
      }
      event.preventDefault();
      event.clipboardData.setData("text/plain", plainText);
      if (typeof htmlText === "string") {
        event.clipboardData.setData("text/html", htmlText);
      }
    }

    var copied = false;
    document.addEventListener("copy", onCopy, true);
    try {
      textarea.focus({ preventScroll: true });
      textarea.select();
      textarea.setSelectionRange(0, textarea.value.length);
      copied = document.execCommand("copy");
    } finally {
      document.removeEventListener("copy", onCopy, true);
      document.body.removeChild(textarea);
      if (selection) {
        selection.removeAllRanges();
        for (var j = 0; j < savedRanges.length; j += 1) {
          selection.addRange(savedRanges[j]);
        }
      }
      if (activeElement && typeof activeElement.focus === "function") {
        try {
          activeElement.focus({ preventScroll: true });
        } catch (_) {
          // Ignore focus errors on detached elements.
        }
      }
    }

    if (!copied) {
      throw new Error("Copy command was rejected by the browser");
    }
  }

  if (typeof window.ClipboardItem === "undefined") {
    window.ClipboardItem = function ClipboardItemFallback(items) {
      this._items = items || {};
      this.types = Object.keys(this._items);
    };
    window.ClipboardItem.prototype.getType = function (type) {
      if (!Object.prototype.hasOwnProperty.call(this._items, type)) {
        return Promise.reject(new Error("Clipboard type not found: " + type));
      }
      return Promise.resolve(this._items[type]).then(function (value) {
        if (value instanceof Blob) {
          return value;
        }
        return new Blob([String(value)], { type: type });
      });
    };
  }

  if (!navigator.clipboard) {
    var fallbackClipboard = {
      writeText: function (text) {
        try {
          copyViaExecCommand(String(text));
          return Promise.resolve();
        } catch (error) {
          return Promise.reject(error);
        }
      },
      write: function (items) {
        var first = Array.isArray(items) && items.length > 0 ? items[0] : null;
        if (!first || typeof first.getType !== "function") {
          return Promise.reject(new Error("No clipboard item provided"));
        }
        var hasPlain = Array.isArray(first.types) && first.types.indexOf("text/plain") !== -1;
        var hasHtml = Array.isArray(first.types) && first.types.indexOf("text/html") !== -1;

        var plainPromise = hasPlain
          ? first.getType("text/plain").then(readBlobAsText)
          : Promise.resolve("");
        var htmlPromise = hasHtml
          ? first.getType("text/html").then(readBlobAsText)
          : Promise.resolve(undefined);

        return Promise.all([plainPromise, htmlPromise]).then(function (results) {
          copyViaExecCommand(results[0], results[1]);
        });
      },
    };

    try {
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: fallbackClipboard,
      });
    } catch (_) {
      // Ignore if the browser prevents defining navigator.clipboard.
    }
  }
})();
