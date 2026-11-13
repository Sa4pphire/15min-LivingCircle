<script setup>
import { computed } from 'vue';
import { poiIconPaths, poiIconViewBox } from './poiIcons.js';

const props = defineProps({ category: { type: String, default: 'navigation_destination' } });
const paths = computed(() => Object.hasOwn(poiIconPaths, props.category)
  ? poiIconPaths[props.category] : poiIconPaths.navigation_destination);
</script>

<template>
  <svg :viewBox="poiIconViewBox" width="1em" height="1em" fill="currentColor" aria-hidden="true" focusable="false">
    <path v-for="(path, index) in paths" :key="index" :d="path" />
  </svg>
</template>
