/* Portal file uploads: several files at once, limited to 20 MB in total.
 *
 * For every <input type="file" data-tm-multi-upload>: photos are shrunk as soon
 * as they are chosen (upload_image_compress.js), so the size shown and checked
 * is the size really sent. With "multiple", choosing again adds to the files
 * already chosen (a browser would replace them, so on a phone only the last
 * photo would be sent). Each file is listed with a remove button.
 *
 * The tutor's assignment forms have their own file list and use tmUploads.
 * The server checks the same limit: UPLOAD_MAX_TOTAL_MB in portal_mixin.py.
 */
(function () {
    'use strict';

    var MAX_TOTAL_MB = 20;
    var MB = 1024 * 1024;
    var WAIT = 'Your files are still being prepared. Please try again in a moment.';
    var chosen = new WeakMap(); // input -> [File]
    var pending = 0;
    // The photo shrinker is a module: it has run (or failed) by this event.
    var pageReady = new Promise(function (resolve) {
        document.addEventListener('DOMContentLoaded', resolve);
    });

    function totalSize(files) {
        return files.reduce(function (sum, f) { return sum + f.size; }, 0);
    }

    var uploads = window.tmUploads = {
        /* Resolves to the files as they will be sent (photos shrunk). */
        prepare: function (files) {
            pending++;
            return pageReady.then(function () {
                var shrink = window.tmShrinkImage || function (f) { return Promise.resolve(f); };
                return Promise.all(files.map(function (f) {
                    return shrink(f).catch(function () { return f; });
                }));
            }).finally(function () { pending--; });
        },
        /* Why these files can't be sent now, or ''. */
        problem: function (files) {
            if (pending) return WAIT;
            var empty = files.find(function (f) { return !f.size; });
            if (empty) return '"' + empty.name + '" is empty (0 KB). Please remove it or choose another file.';
            if (totalSize(files) > MAX_TOTAL_MB * MB) {
                return 'These files are ' + (totalSize(files) / MB).toFixed(1) + ' MB in total. The limit is '
                    + MAX_TOTAL_MB + ' MB. Please remove or reduce some files.';
            }
            return '';
        },
        /* Adds "Total: x of 20 MB", in red with the reason when over the limit. */
        renderTotal: function (list, files) {
            if (!files.length) return;
            var message = uploads.problem(files);
            var total = document.createElement('div');
            total.style.cssText = 'margin-top:4px;font-size:12px;color:' + (message ? '#dc2626' : '#6b7280') + ';';
            total.textContent = message || 'Total: ' + (totalSize(files) / MB).toFixed(1) + ' MB of ' + MAX_TOTAL_MB + ' MB';
            list.appendChild(total);
        },
    };

    function sameFile(a, b) {
        return a.name === b.name && a.size === b.size && a.lastModified === b.lastModified;
    }

    function update(input, files) {
        chosen.set(input, files);
        var transfer = new DataTransfer();
        files.forEach(function (f) { transfer.items.add(f); });
        input.files = transfer.files;
        input.setCustomValidity(uploads.problem(files));

        var list = input.nextElementSibling;
        if (!list || !list.classList.contains('tm-file-list')) {
            list = document.createElement('div');
            list.className = 'tm-file-list';
            input.insertAdjacentElement('afterend', list);
        }
        list.textContent = '';
        files.forEach(function (file, index) {
            var row = document.createElement('div');
            row.style.cssText = 'display:flex;align-items:center;gap:8px;margin-top:4px;padding:4px 10px;background:#f8f9fb;border:1px solid #eaecf0;border-radius:6px;font-size:12px;';
            var name = document.createElement('span');
            name.style.cssText = 'flex:1;min-width:0;overflow-wrap:anywhere;';
            name.textContent = file.name;
            var remove = document.createElement('button');
            remove.type = 'button';
            remove.textContent = 'Remove';
            remove.setAttribute('aria-label', 'Remove ' + file.name);
            remove.style.cssText = 'border:none;background:none;padding:4px;cursor:pointer;color:#dc2626;font-size:12px;';
            remove.addEventListener('click', function () {
                update(input, chosen.get(input).filter(function (f) { return f !== file; }));
            });
            row.append(name, remove);
            list.appendChild(row);
        });
        uploads.renderTotal(list, files);
    }

    function addChosen(input) {
        var added = Array.from(input.files);
        input.setCustomValidity(WAIT);
        uploads.prepare(added).then(function (ready) {
            var files = input.multiple || !ready.length ? (chosen.get(input) || []).slice() : [];
            ready.forEach(function (file) {
                if (!files.some(function (f) { return sameFile(f, file); })) files.push(file);
            });
            update(input, files);
        });
    }

    document.addEventListener('change', function (ev) {
        if (ev.target.matches('input[data-tm-multi-upload]')) addChosen(ev.target);
    });

    // After Back or a reload the browser may put the earlier files back into
    // the input: list and check them like files that were just chosen.
    window.addEventListener('pageshow', function () {
        document.querySelectorAll('input[data-tm-multi-upload]').forEach(function (input) {
            if (input.files.length && !chosen.has(input)) addChosen(input);
        });
    });
})();
