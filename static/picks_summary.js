(function () {
  const data = JSON.parse(document.getElementById('picks-summary-data').textContent);
  const button = document.getElementById('share-picks-button');
  const status = document.getElementById('share-picks-status');
  const downloads = document.getElementById('share-picks-downloads');
  const width = 1080;
  const height = 2340;
  const perPage = 16;
  const lifeColors = { 1: '#ff173b', 2: '#ffdb00', 3: '#00d94c' };
  let pages = [];

  function roundedRect(ctx, x, y, w, h, radius) {
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + w, y, x + w, y + h, radius);
    ctx.arcTo(x + w, y + h, x, y + h, radius);
    ctx.arcTo(x, y + h, x, y, radius);
    ctx.arcTo(x, y, x + w, y, radius);
    ctx.closePath();
  }

  function fitText(ctx, text, maxWidth, initialSize, minSize) {
    let size = initialSize;
    do {
      ctx.font = '700 ' + size + 'px Arial, sans-serif';
      if (ctx.measureText(text).width <= maxWidth) return size;
      size -= 1;
    } while (size >= minSize);
    return minSize;
  }

  function loadBadge(url) {
    return new Promise(function (resolve, reject) {
      const image = new Image();
      image.onload = function () { resolve(image); };
      image.onerror = function () { reject(new Error('A team badge could not be loaded.')); };
      image.src = url;
    });
  }

  function drawBadge(ctx, badge, images, x, y, size) {
    if (badge && badge.outcome) {
      ctx.fillStyle = badge.outcome === 'win' ? '#22c55e' : '#ef4444';
      roundedRect(ctx, x - size * 0.08, y - size * 0.08, size * 1.16, size * 1.16, size * 0.22);
      ctx.fill();
    }
    if (badge && badge.badge_url) {
      const image = images.get(badge.badge_url);
      const scale = Math.min(size / image.width, size / image.height);
      const w = image.width * scale;
      const h = image.height * scale;
      ctx.drawImage(image, x + (size - w) / 2, y + (size - h) / 2, w, h);
    } else if (badge) {
      ctx.fillStyle = '#ffffff';
      ctx.textAlign = 'center';
      fitText(ctx, badge.team_name, size, 22, 12);
      ctx.fillText(badge.team_name, x + size / 2, y + size / 2, size);
    }
  }

  function drawFixture(ctx, text, x, centerY, maxWidth) {
    ctx.font = '700 27px Arial, sans-serif';
    const lines = [];
    text.split(' ').forEach(function (word) {
      const line = lines.length ? lines[lines.length - 1] : '';
      const combined = line ? line + ' ' + word : word;
      if (line && ctx.measureText(combined).width > maxWidth) {
        lines.push(word);
      } else if (lines.length) {
        lines[lines.length - 1] = combined;
      } else {
        lines.push(word);
      }
    });
    lines.forEach(function (line, index) {
      ctx.fillText(line, x, centerY + (index - (lines.length - 1) / 2) * 32, maxWidth);
    });
  }

  function renderPage(players, pageNumber, pageCount, images) {
    const canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext('2d');
    if (!ctx) throw new Error('Your browser could not create the image.');

    const background = ctx.createLinearGradient(0, 0, 0, height);
    background.addColorStop(0, '#15102e');
    background.addColorStop(1, '#0c0921');
    ctx.fillStyle = background;
    ctx.fillRect(0, 0, width, height);
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillStyle = '#ffffff';
    ctx.font = '700 64px Arial, sans-serif';
    ctx.fillText('Matchweek ' + data.matchweek + ' Picks', width / 2, 75);
    ctx.fillStyle = '#cfb4ff';
    ctx.font = '700 32px Arial, sans-serif';
    ctx.fillText('Deadline: ' + data.deadline, width / 2, 132);
    ctx.font = '700 27px Arial, sans-serif';
    ctx.fillText(data.competition_name, width / 2, 179, 1000);
    ctx.fillStyle = '#bd47ff';
    ctx.fillRect(26, 207, width - 52, 4);

    const margin = 20;
    const gap = 10;
    const cardWidth = (width - margin * 2 - gap * 3) / 4;
    const cardHeight = 486;
    players.forEach(function (player, index) {
      const x = margin + (index % 4) * (cardWidth + gap);
      const y = 235 + Math.floor(index / 4) * (cardHeight + gap);
      ctx.fillStyle = '#1c2031';
      ctx.strokeStyle = '#55556d';
      ctx.lineWidth = 2;
      roundedRect(ctx, x, y, cardWidth, cardHeight, 22);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = lifeColors[player.lives];
      roundedRect(ctx, x + cardWidth / 2 - 36, y + 15, 72, 43, 20);
      ctx.fill();
      ctx.fillStyle = player.lives === 2 ? '#171717' : '#ffffff';
      ctx.font = '700 31px Arial, sans-serif';
      ctx.fillText(String(player.lives), x + cardWidth / 2, y + 37);
      ctx.fillStyle = '#ffffff';
      fitText(ctx, player.name, cardWidth - 20, 32, 18);
      ctx.fillText(player.name, x + cardWidth / 2, y + 91, cardWidth - 20);

      if (player.current_pick) {
        drawBadge(ctx, player.current_pick, images, x + 12, y + 157, 90);
        ctx.fillStyle = '#ffffff';
        ctx.textAlign = 'left';
        const fixture = player.fixture || 'Fixture unavailable';
        drawFixture(ctx, fixture, x + 110, y + 202, cardWidth - 118);
        ctx.textAlign = 'center';
      } else {
        ctx.fillStyle = '#cfb4ff';
        ctx.font = '700 24px Arial, sans-serif';
        ctx.fillText('No pick', x + cardWidth / 2, y + 202);
      }

      const badgeSize = 39;
      const badgeGap = 5;
      const total = player.previous_picks.length * badgeSize + Math.max(0, player.previous_picks.length - 1) * badgeGap;
      const start = x + (cardWidth - total) / 2;
      player.previous_picks.forEach(function (badge, i) {
        drawBadge(ctx, badge, images, start + i * (badgeSize + badgeGap), y + cardHeight - 60, badgeSize);
      });
    });

    ctx.fillStyle = '#bd68ff';
    ctx.font = '700 28px Arial, sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText(data.players.length + ' players  •  Page ' + pageNumber + ' of ' + pageCount, width / 2, height - 90);
    return canvas;
  }

  function canvasBlob(canvas) {
    return new Promise(function (resolve, reject) {
      canvas.toBlob(function (blob) {
        if (blob) resolve(blob);
        else reject(new Error('Your browser could not create the image file.'));
      }, 'image/png');
    });
  }

  function showDownloads(message) {
    status.textContent = message;
    downloads.replaceChildren();
    pages.forEach(function (page, index) {
      const link = document.createElement('a');
      link.href = page.url;
      link.download = page.name;
      link.textContent = 'Download image ' + (index + 1) + ' of ' + pages.length;
      link.className = 'button secondary picks-summary-download';
      downloads.appendChild(link);
    });
  }

  async function prepare() {
    if (!data.players.length) {
      button.textContent = 'Save picks images';
      status.textContent = 'There are no players with lives remaining in this matchweek.';
      return;
    }
    const urls = new Set();
    data.players.forEach(function (player) {
      [player.current_pick].concat(player.previous_picks).forEach(function (badge) {
        if (badge && badge.badge_url) urls.add(badge.badge_url);
      });
    });
    const images = new Map(await Promise.all(Array.from(urls, async function (url) {
      return [url, await loadBadge(url)];
    })));
    const pageCount = Math.ceil(data.players.length / perPage);
    for (let index = 0; index < pageCount; index += 1) {
      const canvas = renderPage(data.players.slice(index * perPage, (index + 1) * perPage), index + 1, pageCount, images);
      const blob = await canvasBlob(canvas);
      const name = 'matchweek-' + data.matchweek + '-picks-' + (index + 1) + '.png';
      pages.push({ blob: blob, name: name, url: URL.createObjectURL(blob) });
    }
    button.textContent = 'Save picks images';
    button.disabled = false;
    status.textContent = pageCount + (pageCount === 1 ? ' image ready.' : ' images ready.')
      + ' Tap Save picks images, then choose Save Image in the share sheet.';
  }

  button.addEventListener('click', function () {
    let files;
    let canShare;
    try {
      files = pages.map(function (page) { return new File([page.blob], page.name, { type: 'image/png' }); });
      canShare = navigator.share && navigator.canShare && navigator.canShare({ files: files });
    } catch (error) {
      showDownloads('Image sharing is unavailable. Download each image below.');
      return;
    }
    if (!canShare) {
      showDownloads('Image sharing is unavailable. Download each image below.');
      return;
    }
    navigator.share({ files: files }).then(function () {
      status.textContent = 'Share sheet closed. Tap the button to share the images again.';
    }).catch(function (error) {
      if (error.name === 'AbortError') {
        status.textContent = 'Sharing cancelled. Tap the button to try again.';
      } else {
        console.error('Could not share picks images:', error);
        showDownloads('Could not open the share sheet. Download each image below, or try again.');
      }
    });
  });

  prepare().catch(function (error) {
    console.error('Could not prepare picks images:', error);
    button.textContent = 'Could not prepare images';
    status.textContent = 'Could not prepare the images: ' + error.message + ' Reload the page to retry.';
  });
  window.addEventListener('pagehide', function (event) {
    if (!event.persisted) pages.forEach(function (page) { URL.revokeObjectURL(page.url); });
  });
})();
