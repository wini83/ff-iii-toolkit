<script lang="ts">
  import {
    Chart,
    CategoryScale,
    LineController,
    LineElement,
    LinearScale,
    PointElement,
    Tooltip,
    type ChartOptions
  } from 'chart.js';
  import { getDailyBalances, type MonthlyBalances } from '#lib/api/alior-review.js';

  Chart.register(CategoryScale, LineController, LineElement, LinearScale, PointElement, Tooltip);

  let {
    previewId,
    accountId,
    dateFrom,
    dateTo
  }: {
    previewId: string;
    accountId: number;
    dateFrom: string;
    dateTo: string;
  } = $props();

  const monthFormat = new Intl.DateTimeFormat('en', {
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC'
  });
  const amountFormat = new Intl.NumberFormat(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2
  });
  const differenceFormat = new Intl.NumberFormat(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
    signDisplay: 'exceptZero'
  });

  let selection = $state<{ month: string }>();
  const firstMonth = $derived(`${dateFrom.slice(0, 7)}-01`);
  const lastMonth = $derived(`${dateTo.slice(0, 7)}-01`);
  const month = $derived(selection?.month ?? firstMonth);
  let balances = $state<MonthlyBalances>();
  let error = $state('');
  let loading = $state(true);
  let canvas = $state<HTMLCanvasElement>();
  let differenceCanvas = $state<HTMLCanvasElement>();
  const missingDays = $derived(balances?.days.filter((day) => day.firefly == null).length ?? 0);

  function changeMonth(offset: number) {
    const date = new Date(month);
    date.setUTCMonth(date.getUTCMonth() + offset);
    balances = undefined;
    error = '';
    selection = { month: date.toISOString().slice(0, 10) };
  }

  $effect(() => {
    const request = new AbortController();
    loading = true;
    void getDailyBalances(previewId, accountId, selection?.month ?? firstMonth, request.signal)
      .then((result) => {
        if (!request.signal.aborted) {
          balances = result;
          error = '';
        }
      })
      .catch((cause) => {
        if (!request.signal.aborted) {
          error = cause instanceof Error ? cause.message : 'Cannot load daily balances';
        }
      })
      .finally(() => {
        if (!request.signal.aborted) loading = false;
      });
    return () => request.abort();
  });

  $effect(() => {
    if (!canvas || !balances?.days.length) return;
    const { currency, days } = balances;
    const labels = days.map(({ day }) => String(Number(day.slice(-2))));

    function chartOptions(showDifference: boolean): ChartOptions<'line'> {
      const format = showDifference ? differenceFormat : amountFormat;
      return {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        elements: { line: { borderWidth: 2 }, point: { radius: 2, hitRadius: 8 } },
        interaction: { mode: 'index', intersect: false },
        scales: {
          x: { ticks: { maxTicksLimit: 12, maxRotation: 0 }, grid: { display: false } },
          y: { beginAtZero: showDifference, ticks: { maxTicksLimit: showDifference ? 4 : 6 } }
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: ([item]) => (item ? days[item.dataIndex].day : ''),
              label: ({ dataset, parsed }) =>
                parsed.y == null ? '' : `${dataset.label} ${format.format(parsed.y)} ${currency}`,
              afterBody: ([item]) => {
                if (showDifference || !item) return;
                const difference = days[item.dataIndex].difference;
                return difference == null
                  ? 'Firefly balance unavailable'
                  : `Alior − Firefly ${differenceFormat.format(Number(difference))} ${currency}`;
              }
            }
          }
        }
      };
    }

    const chart = new Chart(canvas, {
      type: 'line',
      data: {
        labels,
        datasets: [
          { label: 'Alior', data: days.map(({ bank }) => Number(bank)), order: 1 },
          {
            label: 'Firefly',
            data: days.map(({ firefly }) => (firefly == null ? null : Number(firefly))),
            borderDash: [5, 4],
            order: 0
          }
        ]
      },
      options: chartOptions(false)
    });
    const differenceChart = differenceCanvas
      ? new Chart(differenceCanvas, {
          type: 'line',
          data: {
            labels,
            datasets: [
              {
                label: 'Alior − Firefly',
                data: days.map(({ difference }) => (difference == null ? null : Number(difference)))
              }
            ]
          },
          options: chartOptions(true)
        })
      : undefined;

    function updateColors() {
      const style = getComputedStyle(document.documentElement);
      const color = (name: string) => style.getPropertyValue(`--color-${name}`).trim();
      const text = color('base-content');
      const grid = color('base-300');
      const charts = differenceChart ? [chart, differenceChart] : [chart];
      for (const current of charts) {
        const isDifference = current === differenceChart;
        const colors = isDifference ? ['accent'] : ['primary', 'secondary'];
        current.data.datasets.forEach((dataset, index) => {
          dataset.borderColor = dataset.backgroundColor = color(colors[index]);
        });
        const axes = current.options.scales;
        if (axes?.x?.ticks) axes.x.ticks.color = text;
        if (axes?.y?.ticks) axes.y.ticks.color = text;
        if (axes?.y?.grid) {
          axes.y.grid.color = isDifference ? ({ tick }) => (tick?.value === 0 ? text : grid) : grid;
        }
        current.update();
      }
    }

    updateColors();
    const observer = new MutationObserver(updateColors);
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme']
    });
    return () => {
      observer.disconnect();
      chart.destroy();
      differenceChart?.destroy();
    };
  });
</script>

<section
  class="border-base-300 min-w-0 space-y-3 border-t pt-3"
  aria-label="Daily closing balances"
>
  <div class="flex flex-wrap items-center justify-between gap-2">
    <h5 class="text-sm font-semibold">
      Daily closing balances{balances ? ` · ${balances.currency}` : ''}
    </h5>
    <div class="flex items-center gap-2 text-sm">
      {#if firstMonth !== lastMonth}
        <button
          type="button"
          class="btn btn-xs"
          aria-label="Previous month"
          disabled={month === firstMonth}
          onclick={() => changeMonth(-1)}
        >
          ‹
        </button>
      {/if}
      <span>{monthFormat.format(new Date(month))}</span>
      {#if firstMonth !== lastMonth}
        <button
          type="button"
          class="btn btn-xs"
          aria-label="Next month"
          disabled={month === lastMonth}
          onclick={() => changeMonth(1)}
        >
          ›
        </button>
      {/if}
    </div>
  </div>

  {#if error}
    <p class="text-warning text-sm" role="status">{error}</p>
  {/if}
  {#if error || missingDays}
    <button
      class="btn btn-xs"
      type="button"
      disabled={loading}
      onclick={() => (selection = { month })}
    >
      Retry daily balances
    </button>
  {/if}
  {#if loading}
    <p class="text-base-content/70 text-sm" role="status">
      {balances ? 'Refreshing daily balances…' : 'Loading daily balances…'}
    </p>
  {/if}
  {#if balances}
    <div class="flex gap-4 text-xs" aria-hidden="true">
      <span class="flex items-center gap-1.5">
        <span class="border-primary w-5 border-t-2"></span>Alior
      </span>
      <span class="flex items-center gap-1.5">
        <span class="border-secondary w-5 border-t-2 border-dashed"></span>Firefly
      </span>
    </div>
    <div
      class="relative h-52 min-w-0 sm:h-60"
      role="img"
      aria-label="Alior and Firefly daily closing balances"
    >
      <canvas bind:this={canvas} aria-hidden="true"></canvas>
    </div>
    {#if missingDays < balances.days.length}
      <div class="border-base-300 space-y-2 border-t pt-3">
        <h6 class="text-sm font-medium">Daily difference · Alior − Firefly</h6>
        <div
          class="relative h-36 min-w-0"
          role="img"
          aria-label="Daily balance difference between Alior and Firefly"
        >
          <canvas bind:this={differenceCanvas} aria-hidden="true"></canvas>
        </div>
      </div>
    {/if}
    {#if missingDays}
      <p class="text-base-content/70 text-xs">
        Firefly balance unavailable for {missingDays} of {balances.days.length} days.
      </p>
    {/if}
    <details class="space-y-2">
      <summary class="cursor-pointer text-sm font-medium">Daily balance values</summary>
      <div class="overflow-x-auto">
        <table class="table-sm table tabular-nums">
          <caption class="sr-only">Daily closing balances in {balances.currency}</caption>
          <thead>
            <tr><th>Date</th><th>Alior</th><th>Firefly</th><th>Alior − Firefly</th></tr>
          </thead>
          <tbody>
            {#each balances.days as day (day.day)}
              <tr>
                <th scope="row">{day.day}</th>
                <td>{amountFormat.format(Number(day.bank))}</td>
                <td>
                  {day.firefly == null ? 'Unavailable' : amountFormat.format(Number(day.firefly))}
                </td>
                <td>
                  {day.difference == null ? '—' : differenceFormat.format(Number(day.difference))}
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    </details>
  {/if}
</section>
