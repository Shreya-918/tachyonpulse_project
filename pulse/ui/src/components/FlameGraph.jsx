import { useEffect, useRef, useState } from "react";
import { select } from "d3";
import flamegraph, { tooltip as flamegraphTooltip } from "d3-flame-graph";

import { alertMatchesFrame } from "../lib/alerts.js";

function useElementWidth(ref) {
  const [width, setWidth] = useState(960);

  useEffect(() => {
    const node = ref.current;
    if (!node) {
      return undefined;
    }
    const update = () => {
      const measured = node.clientWidth || 960;
      setWidth(Math.max(320, Math.floor(measured)));
    };
    update();
    if (typeof ResizeObserver !== "undefined") {
      const observer = new ResizeObserver(update);
      observer.observe(node);
      return () => observer.disconnect();
    }
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, [ref]);

  return width;
}

function selectedFromItem(item) {
  const data = item?.data ?? item ?? {};
  const path = [];
  let current = item;
  while (current) {
    const currentData = current.data ?? current;
    if (currentData && typeof currentData.name === "string") {
      path.push({ name: currentData.name, value: currentData.value });
    }
    current = current.parent;
  }
  path.reverse();
  return { name: data.name, value: data.value, path };
}

function frameName(frame) {
  return frame.getAttribute("name") || frame.__data__?.data?.name || "";
}

function applyAlertHighlight(container, alert) {
  if (!container) {
    return;
  }
  for (const frame of container.querySelectorAll("g.frame")) {
    const name = frameName(frame);
    const matched = Boolean(alert) && alertMatchesFrame(name, alert);
    frame.classList.toggle("frame-alert", matched);
    if (matched) {
      frame.setAttribute("data-alert-match", "true");
    } else {
      frame.removeAttribute("data-alert-match");
    }
  }
}

function applyFrameHighlight(container, highlightFrame) {
  if (!container) {
    return;
  }
  for (const frame of container.querySelectorAll("g.frame")) {
    const matched = Boolean(highlightFrame) && frameName(frame) === highlightFrame;
    frame.classList.toggle("frame-highlight", matched);
    if (matched) {
      frame.setAttribute("data-highlight-match", "true");
    } else {
      frame.removeAttribute("data-highlight-match");
    }
  }
}

export default function FlameGraph({
  tree,
  onSelect,
  highlightAlert = null,
  highlightFrame = null,
  colorMapper = null,
  tooltipFormatter = null,
}) {
  const containerRef = useRef(null);
  const chartRef = useRef(null);
  const onSelectRef = useRef(onSelect);
  const highlightRef = useRef(highlightAlert);
  const highlightFrameRef = useRef(highlightFrame);
  const colorMapperRef = useRef(colorMapper);
  const tooltipFormatterRef = useRef(tooltipFormatter);
  const width = useElementWidth(containerRef);

  useEffect(() => {
    onSelectRef.current = onSelect;
  }, [onSelect]);

  useEffect(() => {
    highlightRef.current = highlightAlert;
  }, [highlightAlert]);

  useEffect(() => {
    highlightFrameRef.current = highlightFrame;
  }, [highlightFrame]);

  useEffect(() => {
    colorMapperRef.current = colorMapper;
  }, [colorMapper]);

  useEffect(() => {
    tooltipFormatterRef.current = tooltipFormatter;
  }, [tooltipFormatter]);

  // Build one chart instance per container width. Rebuilding on every frame would
  // restart d3-flame-graph's enter animation every two seconds and make the graph flicker.
  useEffect(() => {
    const node = containerRef.current;
    if (!node) {
      return undefined;
    }
    const chart = flamegraph()
      .width(width)
      .cellHeight(20)
      .minFrameSize(1)
      .transitionDuration(0)
      .sort(true)
      .selfValue(false)
      .tooltip(
        flamegraphTooltip
          .defaultFlamegraphTooltip()
          .text((item) =>
            tooltipFormatterRef.current
              ? tooltipFormatterRef.current(item)
              : `${item.data.name}: ${item.data.value} samples`,
          ),
      )
      .setColorMapper((item, originalColor) =>
        colorMapperRef.current
          ? colorMapperRef.current(item.data)
          : originalColor,
      )
      .onClick((item) => onSelectRef.current?.(selectedFromItem(item)));
    chartRef.current = chart;
    return () => {
      chartRef.current = null;
      if (typeof chart.destroy === "function") {
        chart.destroy();
      }
      select(node).selectAll("*").remove();
    };
  }, [width]);

  useEffect(() => {
    const node = containerRef.current;
    const chart = chartRef.current;
    if (!node || !chart || !tree) {
      return;
    }
    select(node).datum(tree).call(chart);
    applyAlertHighlight(node, highlightRef.current);
    applyFrameHighlight(node, highlightFrameRef.current);
  }, [tree, width]);

  useEffect(() => {
    applyAlertHighlight(containerRef.current, highlightAlert);
  }, [highlightAlert, tree, width]);

  useEffect(() => {
    applyFrameHighlight(containerRef.current, highlightFrame);
  }, [highlightFrame, tree, width]);

  return (
    <div
      ref={containerRef}
      className="flamegraph"
      data-testid="flamegraph"
      aria-label="Flamegraph"
    />
  );
}
